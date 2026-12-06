"""Tests for bin/_lib_test_evidence.py (#529 S2)."""
from __future__ import annotations

import ast
import contextlib
import gzip
import importlib.util
import json
import pathlib
import re
import sys
import threading
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load_kernel():
    path = REPO / "bin" / "_lib_test_evidence.py"
    spec = importlib.util.spec_from_file_location("_lib_test_evidence", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_lib_test_evidence"] = mod
    spec.loader.exec_module(mod)
    return mod


K = _load_kernel()


def test_generate_run_id_has_the_documented_grammar():
    rid = K.generate_run_id("20260809T142211Z", 4821, 7)
    assert rid == "20260809T142211Z-4821-7"
    assert K.validate_run_id(rid)


def test_validate_run_id_rejects_path_traversal_and_separators():
    for bad in ["", ".", "..", "a/b", "a\\b", "-leading", "a:b", "x" * 129, "a b"]:
        assert not K.validate_run_id(bad), bad


def test_resolve_run_id_prefers_an_explicit_valid_value():
    env = {"CCTALLY_TEST_RUN_ID": "my-run-1"}
    assert K.resolve_run_id(env, "20260809T142211Z", 1, 2) == "my-run-1"


def test_resolve_run_id_refuses_an_explicit_invalid_value():
    env = {"CCTALLY_TEST_RUN_ID": "../escape"}
    try:
        K.resolve_run_id(env, "20260809T142211Z", 1, 2)
    except ValueError as exc:
        assert "CCTALLY_TEST_RUN_ID" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_resolve_run_id_builds_a_distinct_identity_per_matrix_version():
    base = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": "31197585616",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_JOB": "test-linux",
    }
    a = K.resolve_run_id({**base, "CCTALLY_TEST_MATRIX_ID": "3.11"}, "t", 1, 2)
    b = K.resolve_run_id({**base, "CCTALLY_TEST_MATRIX_ID": "3.13"}, "t", 1, 2)
    assert a != b
    assert K.validate_run_id(a) and K.validate_run_id(b)


def test_resolve_evidence_layout_returns_none_without_a_root():
    assert K.resolve_evidence_layout(None, "cctally-dev", "r1") is None
    assert K.resolve_evidence_layout("", "cctally-dev", "r1") is None


def test_resolve_evidence_layout_keys_by_remote_dir_then_run_id():
    layout = K.resolve_evidence_layout("/ev", "cctally-dev", "r1")
    assert layout["run_dir"] == "/ev/cctally-dev/r1"
    assert layout["logs"] == "/ev/cctally-dev/r1/logs"
    assert layout["timings"] == "/ev/cctally-dev/r1/timings"
    assert layout["export"] == "/ev/cctally-dev/r1/export"
    assert layout["outcome"] == "/ev/cctally-dev/r1/export/outcome.json"
    assert layout["failure_context"] == "/ev/cctally-dev/r1/export/failure-context.txt"
    assert layout["manifest"] == "/ev/cctally-dev/r1/manifest.json"


def test_resolve_evidence_layout_refuses_an_unsafe_remote_dir():
    for bad in ["..", "a/b", "", "-x"]:
        try:
            K.resolve_evidence_layout("/ev", bad, "r1")
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad!r}")


def test_classify_failure_marker_covers_every_documented_form():
    hard = [
        "FAIL: something",
        "    FAIL: indented",
        "MISSING GOLDEN: x",
        "RECONCILE FAIL: y",
        "SELF-CHECK FAIL: z",
        "AUDIT FAILURE",
        "FIXTURE-CACHE POISONED",
        "FAILED tests/test_x.py::test_y",
        "ERROR tests/test_x.py",
        "INTERNALERROR> boom",
    ]
    for line in hard:
        assert K.classify_failure_marker(line) == "hard", line
    assert K.classify_failure_marker("WARN: careful") == "supplemental"
    assert K.classify_failure_marker("    WARN: indented") == "supplemental"


def test_classify_failure_marker_does_not_match_a_word_containing_fail():
    for line in ["FAILURE_THRESHOLD=3", "passed: 3 failed: 0", "unFAILing"]:
        assert K.classify_failure_marker(line) is None, line


def test_select_failure_windows_includes_lines_before_the_marker():
    lines = [f"line{i}" for i in range(100)]
    lines[60] = "FAIL: boom"
    windows = K.select_failure_windows(lines, before=5, after=5)
    assert len(windows) == 1
    assert windows[0]["start"] == 55
    assert windows[0]["end"] == 65
    assert windows[0]["kind"] == "hard"


def test_select_failure_windows_merges_overlapping_windows():
    lines = [f"line{i}" for i in range(100)]
    lines[40] = "FAIL: a"
    lines[43] = "FAIL: b"
    windows = K.select_failure_windows(lines, before=5, after=5)
    assert len(windows) == 1
    assert windows[0]["start"] == 35
    assert windows[0]["end"] == 48


def test_select_failure_windows_clamps_at_the_file_edges():
    lines = ["FAIL: first"] + [f"line{i}" for i in range(3)]
    windows = K.select_failure_windows(lines, before=40, after=200)
    assert windows[0]["start"] == 0
    assert windows[0]["end"] == 3


def test_a_merged_window_is_hard_when_any_constituent_marker_is_hard():
    lines = [f"line{i}" for i in range(60)]
    lines[20] = "WARN: careful"
    lines[22] = "FAIL: boom"
    windows = K.select_failure_windows(lines, before=5, after=5)
    assert len(windows) == 1
    assert windows[0]["kind"] == "hard"


def test_a_failing_run_with_no_marker_retains_the_head_and_the_tail():
    # The spec's fallback. Without it a failing run whose log carries no
    # recognised marker produces an empty extract, which is the one case where
    # the reader has nothing else to go on.
    lines = [f"line{i}" for i in range(1000)]
    # Non-vacuity: nothing in this log is a marker, so the fallback is the
    # only thing that can select anything.
    assert all(K.classify_failure_marker(line) is None for line in lines)
    assert K.select_failure_windows(lines) == []
    windows = K.select_failure_windows(lines, failing=True)
    assert [(w["start"], w["end"]) for w in windows] == [
        (0, K.WINDOW_BEFORE_LINES - 1),
        (len(lines) - K.WINDOW_AFTER_LINES, len(lines) - 1),
    ]
    assert {w["kind"] for w in windows} == {"hard"}


def test_the_marker_less_fallback_merges_on_a_short_log():
    lines = [f"line{i}" for i in range(50)]
    windows = K.select_failure_windows(lines, failing=True)
    assert [(w["start"], w["end"]) for w in windows] == [(0, 49)]


def test_the_marker_less_fallback_yields_to_a_real_marker():
    lines = [f"line{i}" for i in range(1000)]
    lines[500] = "FAIL: boom"
    windows = K.select_failure_windows(lines, failing=True)
    assert len(windows) == 1
    assert windows[0]["marker_index"] == 500


def test_allocate_budget_reserves_a_minimum_for_every_failed_subject():
    # The discriminating fixture is a global budget BELOW the per-subject cap.
    # With the cap doing the limiting instead, a plain first-come allocator —
    # the rule the spec forbids — returns the same {noisy: 600, quiet: 20} the
    # allocated rule does, and the test proves nothing about the reservation.
    # Here the noisy subject alone could take the whole budget, so the two
    # rules separate: first-come yields {noisy: 100, quiet: 0}.
    subjects = [
        {"name": "noisy", "hard": 5000, "supplemental": 5000},
        {"name": "quiet", "hard": 20, "supplemental": 0},
    ]
    alloc = K.allocate_budget(subjects, per_subject_cap=5000, global_cap=100)
    assert alloc == {"noisy": 80, "quiet": 20}, alloc
    assert sum(alloc.values()) == 100


def test_allocate_budget_serves_hard_clusters_before_supplemental_ones():
    # The discriminating case: a warning-heavy subject and a subject whose
    # hard cluster needs almost the whole global budget. A reservation that
    # can be spent on warnings would leave the decisive failure truncated.
    subjects = [
        {"name": "warnings", "hard": 10, "supplemental": 5000},
        {"name": "failure", "hard": 400, "supplemental": 0},
    ]
    alloc = K.allocate_budget(subjects, per_subject_cap=600, global_cap=410)
    assert alloc["failure"] == 400, alloc
    assert alloc["warnings"] == 10, alloc


def test_allocate_budget_does_not_depend_on_declaration_order():
    # An odd global budget is the discriminating case. An even one divides
    # exactly, so the sub-unit remainder branch — the only place declaration
    # order could leak in — never runs and the test proves nothing.
    subjects = [
        {"name": "x", "hard": 5000, "supplemental": 0},
        {"name": "y", "hard": 5000, "supplemental": 0},
    ]
    forward = K.allocate_budget(subjects, per_subject_cap=600, global_cap=801)
    backward = K.allocate_budget(
        list(reversed(subjects)), per_subject_cap=600, global_cap=801
    )
    assert forward == backward
    assert forward == {"x": 401, "y": 400}


def test_allocate_budget_never_starves_a_subject_another_could_crowd_out():
    # The property the spec calls a reserved minimum. Equal-share filling is
    # what delivers it; a rule that granted each subject its whole deficit in
    # turn would hand the first subject everything.
    subjects = [
        {"name": name, "hard": 5000, "supplemental": 0} for name in ("a", "b", "c")
    ]
    alloc = K.allocate_budget(subjects, per_subject_cap=600, global_cap=90)
    assert alloc == {"a": 30, "b": 30, "c": 30}


def test_allocate_budget_never_exceeds_either_cap():
    subjects = [
        {"name": f"h{i}", "hard": 10000, "supplemental": 10000} for i in range(10)
    ]
    alloc = K.allocate_budget(subjects, per_subject_cap=600, global_cap=2400)
    assert sum(alloc.values()) <= 2400
    assert max(alloc.values()) <= 600
    assert min(alloc.values()) > 0


def test_allocate_budget_serves_section_demand_only_from_what_is_left():
    # #1122 T5 (round 1, finding 1). Detects: a pytest subject's section
    # demand funded beside the harnesses' hard demand in the joint
    # water-fill, so four harness blocks fall from 550 to 480 lines in the
    # export to pay for it.
    subjects = [{"name": "h%d" % i, "hard": 550, "supplemental": 0}
                for i in range(1, 5)]
    subjects.append({"name": "pytest", "hard": 44, "supplemental": 0,
                     "extra": 556})
    alloc = K.allocate_budget(subjects)
    assert alloc == {"h1": 550, "h2": 550, "h3": 550, "h4": 550, "pytest": 200}
    without = [dict(s) for s in subjects]
    without[-1].pop("extra")
    assert K.allocate_budget(without) == {
        "h1": 550, "h2": 550, "h3": 550, "h4": 550, "pytest": 44}


def _todays_demand(lines):
    """The bridge's pre-#1122 `_subject_windows`, restated."""
    windows = K.select_failure_windows(lines, failing=True)
    hard = sum(w["end"] - w["start"] + 1 for w in windows if w["kind"] == "hard")
    supplemental = sum(
        w["end"] - w["start"] + 1 for w in windows if w["kind"] != "hard")
    return windows, hard, supplemental


def _e3_harness_log():
    """Spec E3: a 1,200-line harness log with `FAIL` markers at 100, 500, 900."""
    lines = ["case %04d ok" % i for i in range(1200)]
    for idx in (100, 500, 900):
        lines[idx] = "FAIL case %04d: rows diverged" % idx
    return lines


@pytest.mark.parametrize("name,log", [
    ("share", ["setup ok", "FAIL share: stdout diverged", "  expected 3"]),
    ("pytest", ["." * 72 + " [100%]", "", "3 failed in 0.10s"]),
    ("share", _e3_harness_log()),
])
def test_subject_failure_windows_keeps_todays_demand_without_sections(name, log):
    # #1122 T5. Detects: a harness subject or a section-less pytest log whose
    # demand moves, which changes its allocation and its rendered bytes.
    windows, hard, supplemental, extra = K.subject_failure_windows(name, log)
    assert (windows, hard, supplemental) == _todays_demand(log)
    assert extra == 0


def test_subject_failure_windows_charges_only_section_lines_no_window_covers():
    # #1122 T5. Detects: section demand double-charged where a captured
    # `ERROR` window already covers part of the section, or demand that
    # shrinks because a captured marker's window is filtered out.
    log = ["." * 72 + " [%3d%%]" % i for i in range(100)]
    log += ["=" * 30 + " FAILURES " + "=" * 30,
            "_" * 20 + " test_a " + "_" * 20]                       # 101
    log += ["        step_%02d = run(%d)" % (i, i) for i in range(60)]  # 102..161
    log += ["tests/t.py:3: AssertionError",                          # 162
            "-" * 20 + " Captured log call " + "-" * 20,             # 163
            "ERROR    root:t.py:5 boom",                             # 164
            "=" * 30 + " warnings summary " + "=" * 30]              # 165
    log += ["  tests/t.py:3: UserWarning: w%d" % i for i in range(400)]
    log += ["=" * 25 + " short test summary info " + "=" * 25,      # 566
            "FAILED tests/t.py::test_a - AssertionError: boom",      # 567
            "1 failed in 0.10s"]                                     # 568
    assert len(log) == 569
    windows, hard, supplemental, extra = K.subject_failure_windows("pytest", log)
    assert (windows, hard, supplemental) == _todays_demand(log)
    assert [(w["start"], w["end"]) for w in windows] == [(124, 364), (527, 568)]
    # Header..locator is 101..162; the ERROR window covers 124..162, and the
    # FAILED row and the counts line sit in the summary's window.
    assert extra == 23
    assert K.subject_failure_windows("share", log)[3] == 0


def test_bound_extract_lines_truncates_an_oversized_line_wholesale():
    out, stats = K.bound_extract_lines(["ok", "x" * 9000], max_line_bytes=100)
    assert out[0] == "ok"
    assert out[1] == "[REDACTED: oversized line]"
    assert stats["oversized_lines"] == 1


def test_bound_extract_lines_stops_at_the_byte_ceiling_and_says_so():
    out, stats = K.bound_extract_lines(["y" * 50] * 100, max_total_bytes=500)
    assert stats["truncated"] is True
    assert stats["omitted_lines"] > 0
    assert any("omitted" in line for line in out[-1:]), out[-1:]


def test_bound_extract_lines_charges_its_own_truncation_notice():
    # The notice is bytes on the same budget. Appending it uncounted put the
    # measured output over a ceiling the function exists to enforce.
    out, stats = K.bound_extract_lines(["y" * 50] * 100, max_total_bytes=500)
    emitted = sum(len(line.encode("utf-8")) + 1 for line in out)
    # timing-budget: `emitted` is a byte count against `max_total_bytes`, not a duration; the guard reads the name as one
    assert emitted <= 500, (emitted, out)
    assert stats["truncated"] is True
    assert out[-1].startswith("[TRUNCATED:")
    assert stats["omitted_lines"] == 100 - (len(out) - 1)


# --------------------------------------------------------------- the transformer

# At least two canaries per class, plus a production-looking sentence that
# matches no secret pattern at all (the second `prose` entry), so a class
# cannot be declared covered on the strength of one lucky literal.
CANARY_CLASSES = {
    "path": [
        "/Users/testuser/.local/share/cctally/stats.db",
        "/Users/testuser/.claude/projects/foo/abc.jsonl",
    ],
    "email": [
        "maintainer@example.invalid",
        "billing.ops@acme-holdings.example.com",
    ],
    "uuid": [
        "908bcb51-4adb-41e2-ae92-727bac1acc6b",
        "3f2b1a0c-9d8e-4f7a-b6c5-d4e3f2a1b0c9",
    ],
    "credential": [
        "Authorization: Bearer sk-ant-oat01-abcdefghijklmnop",
        "api_key=sk-proj-QWERTYUIOPASDFGHJKL",
    ],
    "credential_url": [
        "https://user:hunter2@example.com/x",
        "postgres://svc:s3cr3tpw@db.internal.example/cctally",
    ],
    "opaque_token": [
        "a3f29c81b4d75e6f0a1c2b3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f6071",
        "ZXlKaGJHY2lPaUpJVXpJMU5pSXNJblI1Y0NJNklrcFhWQ0o5YWJjZGVmZ2g",
    ],
    "json_payload": [
        '{"role":"user","content":"my private prompt text"}',
        '{"cwd":"/Users/testuser/work/acme","project":"acme-billing"}',
    ],
    "prose": [
        "The reconciler decided the third quarter numbers were unusual.",
        "Our client asked whether the migration would delay their launch.",
    ],
}

CANARIES = {
    f"{cls}_{i}": raw
    for cls, members in CANARY_CLASSES.items()
    for i, raw in enumerate(members, start=1)
}


def test_every_canary_class_carries_at_least_two_members():
    thin = sorted(cls for cls, members in CANARY_CLASSES.items() if len(members) < 2)
    assert not thin, thin
    assert len(set(CANARIES.values())) == len(CANARIES)


# A stand-in for what the private caller builds from closed, repo-committed
# sources: the tracked harness names, scenario and fixture names
# under `tests/fixtures/`, the reason-code registry in
# `bin/_lib-test-contract.sh`, and the words the shared harness scaffolding
# emits. Deliberately DEFAULT-DENY: it never enumerates what is dangerous, so
# a production identifier nobody registered is redacted for want of a member,
# not for looking suspicious.
KNOWN_TOKENS = frozenset({
    # harness names and the components they decompose into
    "cctally", "test", "all", "diff", "share", "forecast", "project",
    "reconcile", "statusline", "blocks", "migrations", "dashboard", "session",
    "daily", "monthly", "weekly", "report", "setup", "hook", "tick",
    # reason codes and their components
    "case", "floor", "unmet", "harness", "failed", "killed", "pytest",
    "summary", "unreadable", "outcome", "record", "missing", "exit",
    # the estate's own generated diagnostic vocabulary
    "fail", "pass", "warn", "passed", "details", "output", "log", "logs",
    "stdout", "stderr", "json", "golden", "diverged", "mismatch", "boom",
    "product", "infrastructure", "incomplete", "none", "verdict", "timing",
    "total", "shell", "pool", "complete", "in", "cases", "lines", "line",
    "dedup", "benchmark", "phase", "elapsed", "running", "queued", "done",
    "bin", "tests", "docs", "fixtures", "main", "syntax", "error",
    # Units. A unit is a WORD like any other and is registered, not exempted by
    # shape: the digit-adjacency rule that used to exempt `48s` exempted
    # `acme2026` with it.
    "s", "ms", "h", "d", "pp", "kib", "mib", "gib", "q",
    # The kernel's own PLACEHOLDER NAMESPACE, registered by name because
    # provenance rather than shape is what admits a token. A raw line arriving
    # with a literal `<home>` in it is judged word by word like any other, so
    # `<home>` survives on the strength of `home` being vouched for while
    # `<acme-holdings>` is redacted for want of an entry. The previous rule
    # exempted anything SHAPED like a placeholder, which admitted both.
    "home", "repo", "path", "tmp", "tmpdir", "temp", "runner", "private",
    "param", "email", "uuid", "hex", "credential", "url", "redacted",
    "unclassified", "detail", "oversized", "exception", "message",
    "truncated", "omitted",
})


def _ctx(**kw):
    kw.setdefault("known_tokens", KNOWN_TOKENS)
    return K.ScrubContext(
        roots={"home": "/Users/testuser", "repo": "/repo", "tmp": "/tmp"}, **kw
    )


def _closed_ctx():
    """Neither predicate supplied — the fail-closed default the public tree
    runs under, where no path is disclosable and no word is vouched for."""
    return K.ScrubContext(roots={"home": "/Users/testuser", "repo": "/repo",
                                 "tmp": "/tmp"})


def _open_ctx():
    """Both predicates supplied — what the private kernel injects."""
    return _ctx(is_public_path=lambda p: True)


@pytest.mark.parametrize("name,raw", sorted(CANARIES.items()))
def test_every_canary_is_absent_from_the_scrubbed_line(name, raw):
    # A harness marker interpolates arbitrary values, which is exactly how a
    # production-derived value reaches the console.
    carrier = f"FAIL: canary case {raw}"
    # Non-vacuity: the canary must really be in the input. Without this the
    # test would also pass against a transformer that never ran.
    assert raw in carrier
    out = K.scrub_line(carrier, _ctx())
    assert raw not in out, f"{name} survived: {out!r}"


@pytest.mark.parametrize("name,raw", sorted(CANARIES.items()))
def test_every_canary_is_absent_when_it_is_the_whole_line(name, raw):
    # Non-vacuity, stated as a falsifiable precondition rather than as
    # `raw in raw`: the independently written validator confirms the raw line
    # really carries the class this canary stands for. A canary that matched
    # no forbidden shape would fail here instead of passing on an empty
    # premise.
    assert K.validate_export([raw], ROOTS), f"{name} is not a secret shape"
    out = K.scrub_line(raw, _ctx())
    assert raw not in out, f"{name} survived: {out!r}"


def test_a_safe_control_line_survives_byte_for_byte():
    # Without this the suite would pass against a scrubber that redacts
    # everything, which is safe and useless. The line takes the ORDINARY path
    # — no structured prefix, no marker — so what it proves is that the
    # general classifier admits genuinely safe content.
    safe = "shell pool complete in 544s"
    assert K.scrub_line(safe, _ctx()) == safe


def test_a_control_byte_is_not_admitted_as_blank_whitespace():
    """A bare control byte must not ride through the blank-line exemption."""
    out = K.scrub_line("\x1f", _ctx())
    assert out == K.UNCLASSIFIED_PLACEHOLDER, out
    assert K.validate_export([out], ROOTS) == []


def test_a_generated_progress_line_survives_byte_for_byte():
    # The progress family reaches the export through the prefix path, whose
    # suffix is scrubbed; a real completion line must still come back whole.
    safe = "[ 12/56] FAIL  share             product      3 failed   112s"
    assert K.scrub_line(safe, _ctx()) == safe


# A sentence that no typed pattern matches, so the only thing that can stop
# it is the structural classification of the line that carries it.
TAIL_CANARY = "the client hated the quarterly numbers"

# One sample per verbatim pattern, index-aligned. Adding a pattern without
# adding its sample fails the length assertion below, which is the point: a
# seventh unanchored pattern cannot be slipped in unexamined.
VERBATIM_SAMPLES = (
    "",
    "-----",
    "@@ -1,4 +1,4 @@",
    "Traceback (most recent call last):",
)

PREFIX_SAMPLES = (
    "[ 12/56]",
    "[cctally-test-all]",
    "passed: 340",
    "Total:",
    "Timing:",
    "Verdict:",
)


def test_every_verbatim_pattern_is_anchored_at_end_of_line():
    # `re.match` is prefix-only, so an unanchored pattern in the verbatim tier
    # returns an arbitrary tail untouched. This is the static half of the
    # guard; the behavioural half is the next test.
    for pattern in K._STRUCTURED_VERBATIM:
        assert pattern.pattern.endswith(("$", r"\Z")), pattern.pattern


def test_no_verbatim_pattern_admits_an_arbitrary_tail():
    assert len(VERBATIM_SAMPLES) == len(K._STRUCTURED_VERBATIM)
    for idx, pattern in enumerate(K._STRUCTURED_VERBATIM):
        sample = VERBATIM_SAMPLES[idx]
        # Non-vacuity: the sample really is a member of this pattern's class,
        # and really does survive whole.
        assert pattern.match(sample), (idx, sample)
        assert K.scrub_line(sample, _ctx()) == sample, (idx, sample)
        tainted = f"{sample} {TAIL_CANARY}"
        assert TAIL_CANARY in tainted
        assert TAIL_CANARY not in K.scrub_line(tainted, _ctx()), (idx, tainted)


def test_no_verbatim_pattern_admits_a_canary_anywhere_inside_it():
    # An APPEND-ONLY guard cannot observe a free field in the MIDDLE of a
    # pattern: appending to `---- share FAIL details ----` breaks the required
    # trailing dashes, so the tainted line stops matching and the guard passes
    # while the hole stays open. Inserting at every position is what makes a
    # mid-pattern free field visible.
    assert len(VERBATIM_SAMPLES) == len(K._STRUCTURED_VERBATIM)
    for idx, sample in enumerate(VERBATIM_SAMPLES):
        for cut in range(len(sample) + 1):
            tainted = sample[:cut] + TAIL_CANARY + sample[cut:]
            # Non-vaciuty, per position: the canary really is in the carrier
            # at the position under test.
            assert tainted[cut:cut + len(TAIL_CANARY)] == TAIL_CANARY
            out = K.scrub_line(tainted, _ctx())
            assert TAIL_CANARY not in out, (idx, cut, tainted, out)


def test_no_prefix_pattern_admits_a_canary_anywhere_inside_it():
    for head in PREFIX_SAMPLES:
        for cut in range(len(head) + 1):
            tainted = head[:cut] + TAIL_CANARY + head[cut:] + " tail"
            assert TAIL_CANARY in tainted
            out = K.scrub_line(tainted, _ctx())
            assert TAIL_CANARY not in out, (head, cut, out)


def test_no_prefix_pattern_passes_its_tail_through():
    assert len(PREFIX_SAMPLES) == len(K._STRUCTURED_PREFIX)
    for pattern, head in zip(K._STRUCTURED_PREFIX, PREFIX_SAMPLES):
        line = f"{head} {TAIL_CANARY}"
        match = pattern.match(line)
        # Non-vacuity: the pattern matches, and matches only the generated
        # head, so everything after it is content the transformer must scrub.
        assert match and match.end() <= len(head), (pattern.pattern, line)
        out = K.scrub_line(line, _ctx())
        assert out.startswith(head), out
        assert TAIL_CANARY not in out, out


@pytest.mark.parametrize("line,secret", [
    ("Timing: /root/secrets/prod.db", "/root/secrets/prod.db"),
    ("[ 3/56] the merger with Acme closes on Friday",
     "the merger with Acme closes on Friday"),
    ("[cctally-test-all] client Acme wants the numbers today",
     "client Acme wants the numbers today"),
    ("passed: 3 and the client hated it", "and the client hated it"),
    ("Total: /Volumes/EXTERNAL/repos/cctally-dev/tests/fixtures/x",
     "/Volumes/EXTERNAL/repos/cctally-dev/tests/fixtures/x"),
])
def test_a_structured_prefix_never_discloses_what_follows_it(line, secret):
    # Non-vacuity: the secret is genuinely present in the carrier line, at the
    # exact position the prefix rule used to wave through.
    assert secret in line
    out = K.scrub_line(line, _ctx())
    assert secret not in out, out
    assert K.validate_export([out], ROOTS) == [], out


def test_registered_reason_codes_and_counters_survive():
    for safe in [
        "FAIL",
        "passed: 340   failed: 0",
        "case-floor-unmet",
        "Timing: total=1054s  shell-pool=548s  pytest=506s",
        "[cctally-test-all] shell pool complete",
        "Verdict: product",
    ]:
        assert K.scrub_line(safe, _ctx()) == safe, safe


def test_a_marker_keeps_its_prefix_and_scrubs_its_dynamic_suffix():
    line = "FAIL: dedup /Users/testuser/.claude/projects/x/a.jsonl"
    out = K.scrub_line(line, _ctx())
    assert out.startswith("FAIL:")
    assert "/Users/testuser" not in out
    assert "<home>" in out


def test_a_marker_suffix_carrying_a_json_payload_is_redacted():
    # A marker prefix is generated text; its suffix is not, and a structured
    # payload interpolated after the prefix must not ride out on the marker's
    # authority.
    line = 'FAIL: replay {"role":"user","content":"my private prompt text"}'
    out = K.scrub_line(line, _ctx())
    assert out.startswith("FAIL:")
    assert "private prompt text" not in out


def test_unclassifiable_prose_is_redacted_not_passed_through():
    out = K.scrub_line(CANARIES["prose_1"], _ctx())
    assert out == "[REDACTED: unclassified line]"


def test_single_quoted_prose_is_redacted_when_vocabulary_misses_it(monkeypatch):
    """Python repr prose must not depend on the vocabulary backstop alone."""
    raw = "assert 'acme holdings quarterly merger summary' == expected"
    monkeypatch.setattr(K, "unknown_vocabulary", lambda text, ctx, spans=(): [])
    out = K.scrub_line(raw, _open_ctx())
    assert "acme holdings quarterly merger summary" not in out, out


def test_prose_carrying_a_known_root_is_still_redacted():
    # Substituting a known root does not make the rest of the sentence safe.
    line = (
        "The reconciler read /Users/testuser/x and decided the client "
        "numbers were unusual."
    )
    out = K.scrub_line(line, _ctx())
    assert "reconciler" not in out
    assert "/Users/testuser" not in out


def test_a_repo_relative_path_is_redacted_without_a_public_predicate():
    out = K.scrub_line("bin/cctally-test-remote:1955: boom", _ctx())
    assert "cctally-test-remote" not in out


def test_a_repo_relative_path_survives_when_the_predicate_says_public():
    ctx = _ctx(is_public_path=lambda p: p == "bin/cctally-test-all")
    out = K.scrub_line("bin/cctally-test-all:373: boom", ctx)
    assert "bin/cctally-test-all" in out
    out2 = K.scrub_line("bin/cctally-test-remote:1: boom", ctx)
    assert "cctally-test-remote" not in out2


def test_a_shell_default_does_not_hide_an_absolute_path_as_relative():
    line = 'local TMPDIR="${TMPDIR:-/tmp}"'
    ctx = K.ScrubContext(
        is_public_path=lambda path: True,
        known_tokens=KNOWN_TOKENS | {"local"},
    )
    out = K.scrub_line(line, ctx)
    assert out != line, out
    assert "/tmp" not in out, out
    assert K.validate_export([out], ROOTS) == []


def test_diff_coordinates_survive_but_payload_without_provenance_does_not():
    ctx = _ctx()
    assert K.scrub_line("@@ -1,4 +1,4 @@", ctx) == "@@ -1,4 +1,4 @@"
    out = K.scrub_line("+  some actual golden payload", ctx)
    assert out == "[REDACTED: unclassified line]"


def test_a_diff_context_line_is_redacted_without_provenance():
    # A unified diff's context lines carry the same payload its `+` and `-`
    # lines do; the only difference is the leading character.
    # The payload is deliberately one the ordinary classifier would admit, so
    # the test discriminates: it fails against a transformer that has no
    # context-line branch at all.
    payload = "share diff diverged 340 cases"
    line = f" {payload}"
    assert payload in line
    assert K._is_ordinary(payload, _ctx())
    out = K.scrub_line(line, _ctx())
    assert payload not in out, out
    assert out == K.UNCLASSIFIED_PLACEHOLDER, out


def test_a_pytest_node_identifier_is_gated_on_the_public_path_predicate():
    ctx = _ctx(is_public_path=lambda p: p == "tests/test_share.py")
    assert K.scrub_line("FAILED tests/test_share.py::test_x[case-1]", ctx) == (
        "FAILED tests/test_share.py::test_x[<param>]"
    )
    # A path the predicate answers "not public" for. It is deliberately a
    # name no file in this tree carries: a public test that spells a real
    # mirror-private path breaks the published suite, which
    # `tests/test_public_test_dep_closure.py` exists to catch.
    private = "FAILED tests/test_a_private_harness.py::test_ledger"
    assert "tests/test_a_private_harness.py" in private
    assert not ctx.path_is_public("tests/test_a_private_harness.py")
    out = K.scrub_line(private, ctx)
    assert out == "FAILED <path>::test_ledger", out


def test_a_pytest_short_frame_keeps_only_public_path_line_and_exception_class():
    ctx = _ctx(is_public_path=lambda p: p == "tests/test_share.py")
    assert K.scrub_line("tests/test_share.py:42: AssertionError", ctx) == (
        "tests/test_share.py:42: AssertionError"
    )
    assert K.scrub_line(
        "tests/test_a_private_harness.py:9: AssertionError", ctx
    ) == "<path>:9: AssertionError"


def test_a_pytest_assertion_keeps_safe_structure_and_scrubs_dynamic_values():
    safe = ">       assert 2 + 2 == 5"
    assert K.scrub_line(safe, _ctx()) == safe

    secret = "/Users/testuser/.claude/projects/x/secret.jsonl"
    scrubbed = K.scrub_line(f">       assert False, {secret!r}", _ctx())
    assert scrubbed.startswith(">       assert")
    assert secret not in scrubbed
    assert "/Users/testuser" not in scrubbed


def test_summary_line_retains_node_and_exception_class():
    ctx = _closed_ctx()          # neither predicate supplied
    out = K.scrub_line(
        "FAILED tests/x.py::test_y - TimeoutError: timed out", ctx)
    assert out == "FAILED <path>::test_y - TimeoutError: [REDACTED: exception message]"


@pytest.mark.parametrize("raw,expected", [
    ("FAILED tests/x.py::test_y@f17-0 - TimeoutError: timed out",
     "FAILED tests/x.py::test_y - TimeoutError: [REDACTED: exception message]"),
    ("FAILED tests/x.py::test_y[acme_private_token]@f17-3 - ValueError: bad",
     "FAILED tests/x.py::test_y[<param>] - ValueError: [REDACTED: exception message]"),
    ("FAILED tests/x.py::TestThing::test_y@g - ValueError: bad",
     "FAILED tests/x.py::TestThing::test_y - ValueError: [REDACTED: exception message]"),
    ("ERROR tests/x.py::test_y@f17-1",
     "ERROR tests/x.py::test_y"),
], ids=["plain", "parametrized", "class-nested", "no-tail"])
def test_an_xdist_group_suffix_is_stripped_and_the_class_kept(raw, expected):
    """Review I3c F6: under `--dist loadgroup` xdist appends `@<group>` to a
    grouped node id. After a parameter span the suffix stopped the tail rule
    from matching, so the exception class was lost; after a plain name it
    was recorded as part of the node."""
    assert K.scrub_line(raw, _open_ctx()) == expected


def test_indented_summary_line_takes_the_node_rule_not_the_marker_rule():
    ctx = _closed_ctx()
    out = K.scrub_line(
        "  FAILED tests/x.py::test_y - TimeoutError: timed out", ctx)
    assert out == "  FAILED <path>::test_y - TimeoutError: [REDACTED: exception message]"


def test_parameter_values_are_still_normalized_in_the_tail_form():
    ctx = _open_ctx()            # both predicates supplied
    out = K.scrub_line(
        "FAILED tests/x.py::test_y[acme_private_token] - ValueError: bad", ctx)
    assert "acme_private_token" not in out
    assert out == "FAILED tests/x.py::test_y[<param>] - ValueError: [REDACTED: exception message]"


# A parameter id is production content, and pytest writes it into the node id
# verbatim — spaces, brackets and all. `tests/` holds 309 parametrize argument
# constants containing a space, so every form below is reachable today.
UNSAFE_PARAMETER_IDS = (
    "elapsed_hours<24-less than 24 hours into the week",
    "the client hated the quarterly numbers",
    "nested[inner]value",
    "trailing]bracket",
    "acme_private_token",
)


@pytest.mark.parametrize("param", UNSAFE_PARAMETER_IDS)
@pytest.mark.parametrize("ctx_name", ("closed", "open"))
def test_a_parameter_id_is_normalized_whole_in_both_contexts(ctx_name, param):
    # The node group used to stop at the first whitespace, so a parameter id
    # carrying a space was truncated mid-value and the truncated span — which
    # has no closing bracket — was never normalized. The fragment was then
    # published: the transformer emitted it and the validator could not see
    # it either, because its leg required the span to close.
    ctx = _closed_ctx() if ctx_name == "closed" else _open_ctx()
    raw = f"FAILED tests/x.py::test_y[{param}] - ValueError: boom"
    out = K.scrub_line(raw, ctx)
    for word in param.split():
        assert word not in out, (raw, out)
    assert "[<param>]" in out, out
    assert K.validate_export([out], ROOTS) == [], out


def test_a_class_nested_node_id_keeps_its_class_and_normalizes_its_parameter():
    # The widened node group must still admit the `::Class::test` form, whose
    # second separator is neither whitespace nor a bracket.
    out = K.scrub_line(
        "FAILED tests/x.py::TestThing::test_y[secret value] - ValueError: b",
        _open_ctx(),
    )
    assert out == (
        "FAILED tests/x.py::TestThing::test_y[<param>] - "
        "ValueError: [REDACTED: exception message]"
    ), out


@pytest.mark.parametrize("param", UNSAFE_PARAMETER_IDS)
@pytest.mark.parametrize("ctx_name", ("closed", "open"))
def test_no_retained_bracket_span_is_anything_but_the_placeholder(ctx_name, param):
    # The invariant behind the normalizer, asserted over the EMITTED bytes:
    # every `[` a node line retains opens either the parameter placeholder or
    # one of the kernel's own redaction placeholders, and nothing else.
    ctx = _closed_ctx() if ctx_name == "closed" else _open_ctx()
    allowed = {
        "[<param>]",
        K.EXCEPTION_MESSAGE_PLACEHOLDER,
        K.UNCLASSIFIED_PLACEHOLDER,
        K.UNCLASSIFIED_DETAIL,
        K.JSON_PLACEHOLDER,
    }
    for raw in (
        f"FAILED tests/x.py::test_y[{param}]",
        f"FAILED tests/x.py::test_y[{param}] - ValueError: boom",
        f"  ERROR tests/x.py::test_y[{param}] - ValueError: boom",
        f"FAILED tests/x.py::test_y[{param}",
    ):
        out = K.scrub_line(raw, ctx)
        spans = re.findall(r"\[[^\[\]]*\]", out)
        assert set(spans) <= allowed, (raw, out, spans)
        assert out.count("[") == len(spans), (raw, out)


def test_unrecognized_tail_class_drops_the_tail_and_keeps_the_node():
    ctx = _open_ctx()
    out = K.scrub_line("FAILED tests/x.py::test_y - some prose here", ctx)
    assert out == "FAILED tests/x.py::test_y"


def test_e_gutter_retains_the_exception_class():
    ctx = _closed_ctx()
    out = K.scrub_line("E   TimeoutError: timed out", ctx)
    assert out == "E   TimeoutError: [REDACTED: exception message]"


def test_e_gutter_assertion_form_is_unchanged():
    ctx = _closed_ctx()
    line = "E       assert 1 == 2"
    assert K.scrub_line(line, ctx) == line


def test_nested_e_gutter_does_not_recurse():
    ctx = _closed_ctx()
    out = K.scrub_line("E   E   TimeoutError: timed out", ctx)
    assert out == "E   " + K.UNCLASSIFIED_PLACEHOLDER


def test_counters_line_is_retained_without_a_vocabulary():
    ctx = _closed_ctx()
    line = "1 failed, 100 passed, 3 skipped in 45.67s"
    assert K.scrub_line(line, ctx) == line


def test_counters_banner_form_is_retained_without_a_vocabulary():
    ctx = _closed_ctx()
    line = "=========== 1 failed, 100 passed in 12.34s ==========="
    assert K.scrub_line(line, ctx) == line


def test_counters_grammar_rejects_an_unknown_word():
    ctx = _closed_ctx()
    out = K.scrub_line("1 failed, 100 sprocketed in 45.67s", ctx)
    assert out == K.UNCLASSIFIED_PLACEHOLDER


def test_counters_grammar_rejects_trailing_prose():
    ctx = _closed_ctx()
    out = K.scrub_line("1 failed, 100 passed in 45.67s -- on host alpha", ctx)
    assert out == K.UNCLASSIFIED_PLACEHOLDER


def test_counters_grammar_admits_the_parenthetical_duration_pytest_really_emits():
    # `format_session_duration` appends ` (H:MM:SS)` once a session runs a
    # minute or longer, and every authoritative pytest leg does. Without this
    # form the rule would be dead on the only line it exists for.
    ctx = _closed_ctx()
    line = "==== 1 failed, 340 passed, 3 skipped in 506.20s (0:08:26) ===="
    assert K.scrub_line(line, ctx) == line


def test_the_counters_rule_is_anchored_at_both_ends():
    assert K._PYTEST_COUNTERS_RE.pattern.startswith("^")
    assert K._PYTEST_COUNTERS_RE.pattern.endswith("$")


def test_the_counters_rule_admits_no_canary_at_any_position():
    # The append-only form of this guard cannot see a free field in the
    # middle of an anchored pattern, so the canary is inserted at every
    # position instead.
    sample = "1 failed, 100 passed, 3 skipped in 45.67s"
    assert K.scrub_line(sample, _closed_ctx()) == sample
    for cut in range(len(sample) + 1):
        tainted = sample[:cut] + TAIL_CANARY + sample[cut:]
        assert tainted[cut:cut + len(TAIL_CANARY)] == TAIL_CANARY
        out = K.scrub_line(tainted, _closed_ctx())
        assert TAIL_CANARY not in out, (cut, tainted, out)


def test_the_node_tail_never_retains_an_exception_message():
    # The message is captured only so it cannot ride out on the node rule's
    # authority; it must never appear in the output.
    ctx = _open_ctx()
    secret = "the client hated the quarterly numbers"
    out = K.scrub_line(f"FAILED tests/x.py::test_y - ValueError: {secret}", ctx)
    assert secret not in out, out
    assert out.endswith(K.EXCEPTION_MESSAGE_PLACEHOLDER), out


def test_the_gutter_authorizes_no_payload_of_its_own():
    ctx = _closed_ctx()
    secret = "the client hated the quarterly numbers"
    out = K.scrub_line(f"E   {secret}", ctx)
    assert secret not in out, out
    assert out == "E   " + K.UNCLASSIFIED_PLACEHOLDER, out


def test_the_marker_vocabulary_and_the_marker_prefix_rule_agree():
    # `SUPPLEMENTAL_MARKERS` requires the colon; the prefix rule must require
    # it too, or `WARN` and `WARN:` are two vocabularies pretending to be one.
    for marker in K.HARD_MARKERS + K.SUPPLEMENTAL_MARKERS:
        assert marker in K._MARKER_PREFIX_RE.pattern, marker
    assert K.classify_failure_marker("WARN careful") is None
    # A bare `WARN` is not a marker, so it must not buy its line a retained
    # prefix. Free-form text after it is redacted whole, not after a `WARN`.
    assert K.scrub_line("WARN the client hated the numbers", _ctx()) == (
        K.UNCLASSIFIED_PLACEHOLDER
    )
    assert K.scrub_line("WARN: the client hated the numbers", _ctx()) == (
        f"WARN: {K.UNCLASSIFIED_DETAIL}"
    )


def test_the_vocabulary_boundary_is_pinned_from_both_sides():
    # Without both sides the mechanism floats: a rule that vouched for
    # everything, or for nothing, would leave one of these two assertions
    # green on its own.
    vouched = "shell pool complete in 544s"
    assert K.unknown_vocabulary(vouched, _ctx()) == []
    assert K.scrub_line(vouched, _ctx()) == vouched
    # One word changed, and only that word is outside the vocabulary.
    unvouched = "shell pool complete quickly in 544s"
    assert K.unknown_vocabulary(unvouched, _ctx()) == ["quickly"]
    assert K.scrub_line(unvouched, _ctx()) == K.UNCLASSIFIED_PLACEHOLDER


@pytest.mark.parametrize("fragment", [
    "The client hates this",
    "client asked about layoffs",
    "FAIL: golden mismatch for example-billing",
])
def test_a_short_production_fragment_is_redacted_by_provenance(fragment):
    # These are four-word fragments, which is exactly the length a linguistic
    # rule reads as a label rather than as a sentence. Tuning that rule moved
    # the boundary without closing the class; the vocabulary rule closes it,
    # because none of these words is one this repository registered.
    assert K.unknown_vocabulary(fragment, _ctx())
    scrubbed = K.scrub_line(fragment, _ctx())
    assert fragment not in scrubbed, scrubbed
    for word in ("client", "layoffs", "example", "billing"):
        assert word not in scrubbed, (word, scrubbed)


def test_a_diff_file_header_has_its_path_normalized():
    ctx = _ctx()
    out = K.scrub_line("--- /Users/testuser/.claude/projects/x/a.jsonl", ctx)
    assert out.startswith("---")
    assert "/Users/testuser" not in out


def test_a_section_rule_carrying_a_path_is_not_waved_through():
    out = K.scrub_line("---- /Users/testuser/secret ----", _ctx())
    assert "/Users/testuser" not in out


def test_json_of_an_unknown_schema_is_redacted_whole():
    out = K.scrub_line('{"unknown_key": "value", "other": 1}', _ctx())
    assert "value" not in out


def test_an_exception_line_keeps_its_class_and_drops_its_message():
    out = K.scrub_line("ValueError: user maintainer@example.invalid is unknown", _ctx())
    assert out.startswith("ValueError:")
    assert "maintainer@example.invalid" not in out
    assert "unknown" not in out


def test_a_traceback_frame_keeps_a_public_file_and_line_only():
    ctx = _ctx(is_public_path=lambda p: p == "bin/cctally-test-all")
    out = K.scrub_line('  File "/repo/bin/cctally-test-all", line 42, in main', ctx)
    assert out == '  File "bin/cctally-test-all", line 42, in main'
    private = K.scrub_line('  File "/repo/bin/cctally-test-remote", line 9, in x', ctx)
    assert "cctally-test-remote" not in private
    assert "line 9" in private


def test_build_scrubbed_extract_labels_each_subject_and_honours_allocation():
    subject_lines = {
        "share": ["FAIL: a", "detail one", "detail two"],
        "diff": ["FAIL: b"],
    }
    alloc = {"share": 4, "diff": 2}
    out = K.build_scrubbed_extract(subject_lines, _ctx(), alloc)
    text = "\n".join(out)
    assert "share" in text and "diff" in text
    assert sum(1 for line in out if line.startswith("FAIL:")) == 2


def test_build_scrubbed_extract_without_clusters_keeps_both_ends_of_the_log():
    # The flat path, with no clusters passed: an over-budget log keeps both
    # ends of its line list, states how many lines went, and names the log
    # that still holds all of them. Taking the first `budget` lines drops the
    # end of the log entirely, which is usually what ended the run.
    lines = [f"FAIL: case {i}" for i in range(10)]
    out = K.build_scrubbed_extract({"share": lines}, _ctx(), {"share": 4})
    body = [line for line in out if not line.startswith("---- ")]
    assert body[0] == "FAIL: case 0"
    assert body[-1] == "FAIL: case 9"
    notices = [line for line in body if line.startswith("[OMITTED:")]
    assert len(notices) == 1, body
    assert "8" in notices[0], notices[0]
    assert "logs/share.log" in notices[0], notices[0]
    assert K.validate_export(out, ROOTS) == []


def test_build_scrubbed_extract_names_a_caller_supplied_log():
    out = K.build_scrubbed_extract(
        {"share": [f"FAIL: case {i}" for i in range(6)]},
        _ctx(),
        {"share": 3},
        log_names={"share": "logs/share-rerun.log"},
    )
    assert any("logs/share-rerun.log" in line for line in out), out


def test_build_scrubbed_extract_does_not_split_a_subject_within_budget():
    lines = [f"FAIL: case {i}" for i in range(3)]
    out = K.build_scrubbed_extract({"share": lines}, _ctx(), {"share": 4})
    assert out == ["---- share ----", *lines]


def test_build_scrubbed_extract_skips_a_subject_with_no_budget():
    assert K.build_scrubbed_extract({"s": ["FAIL: diff"]}, _ctx(), {"s": 0}) == []
    # One line buys a header with nothing under it, which reports nothing
    # the run manifest does not already carry.
    assert K.build_scrubbed_extract({"s": ["FAIL: diff"]}, _ctx(), {"s": 1}) == []
    assert K.build_scrubbed_extract({"s": ["FAIL: diff"]}, _ctx(), {"s": 2}) == [
        "---- s ----", "FAIL: diff",
    ]


def test_build_scrubbed_extract_charges_its_header_and_its_notice():
    # The header and the `[OMITTED: …]` notice are lines in the emitted file,
    # so a budget that does not charge them is not a budget. Emitting six
    # lines against an allocation of four made the run-wide cap advisory:
    # 56 subjects at 4 allocated 224 lines and emitted 336.
    lines = [f"FAIL: case {i}" for i in range(20)]
    out = K.build_scrubbed_extract({"share": lines}, _ctx(), {"share": 4})
    assert len(out) == 4, out
    assert out[0] == "---- share ----"
    assert sum(1 for line in out if line.startswith("[OMITTED:")) == 1


def test_the_whole_extract_stays_inside_the_run_wide_allocation():
    subjects = {f"h{i:02d}": [f"FAIL: case {n}" for n in range(30)] for i in range(56)}
    alloc = {name: 4 for name in subjects}
    out = K.build_scrubbed_extract(subjects, _ctx(), alloc)
    # Non-vacuity: every subject really did overflow its allocation, so the
    # accounting is exercised rather than trivially satisfied.
    assert all(len(v) > alloc[k] for k, v in subjects.items())
    assert len(out) <= sum(alloc.values()), (len(out), sum(alloc.values()))


def test_build_scrubbed_extract_does_not_split_a_cluster():
    # A flat line list has no cluster boundaries in it, so a line-level head
    # and tail cuts through the middle of a cluster. With the boundaries, a
    # body that holds both clusters keeps each of them whole (#1128: the
    # clusters share the body, so the log's last cluster must not end at the
    # last line, or its kept tail and the flat tail coincide).
    lines = [f"FAIL: case {i}" for i in range(10)]
    clusters = {"share": [(1, 3), (5, 7)]}
    out = K.build_scrubbed_extract(
        {"share": lines}, _ctx(), {"share": 8}, clusters=clusters
    )
    body = [line for line in out if not line.startswith(("---- ", "[OMITTED:"))]
    assert body == [f"FAIL: case {i}" for i in (1, 2, 3, 5, 6, 7)], body
    # The discriminating half: a line-level split at the same budget gives
    # the first three and the last three lines, cutting both clusters.
    flat = K.build_scrubbed_extract({"share": lines}, _ctx(), {"share": 8})
    flat_body = [line for line in flat
                 if not line.startswith(("---- ", "[OMITTED:"))]
    assert flat_body == [f"FAIL: case {i}" for i in (0, 1, 2, 7, 8, 9)], flat_body


def test_cluster_boundaries_may_arrive_in_the_shape_select_failure_windows_emits():
    # The windows the kernel already computes are dicts, so accepting them
    # directly removes the one place the two shapes could be wired up wrong
    # without failing loudly.
    lines = [f"FAIL: case {i}" for i in range(6)]
    windows = [{"start": 0, "end": 2, "kind": "hard"},
               {"start": 3, "end": 5, "kind": "hard"}]
    as_dicts = K.build_scrubbed_extract(
        {"share": lines}, _ctx(), {"share": 6}, clusters={"share": windows}
    )
    as_pairs = K.build_scrubbed_extract(
        {"share": lines}, _ctx(), {"share": 6}, clusters={"share": [(0, 2), (3, 5)]}
    )
    assert as_dicts == as_pairs


def test_build_scrubbed_extract_retains_both_ends_when_both_clusters_fit():
    lines = [f"FAIL: case {i}" for i in range(6)]
    out = K.build_scrubbed_extract(
        {"share": lines}, _ctx(), {"share": 6}, clusters={"share": [(0, 1), (4, 5)]}
    )
    body = [line for line in out if not line.startswith(("---- ", "[OMITTED:"))]
    assert body == ["FAIL: case 0", "FAIL: case 1",
                    "FAIL: case 4", "FAIL: case 5"], body


def _numbered_log(total=300):
    # Vouched filler, so a retained line is legible and the test can say
    # exactly which indices came back rather than counting placeholders.
    return [f"line {i}" for i in range(total)]


def test_build_scrubbed_extract_selects_from_the_clusters_not_the_ends():
    # With clusters, the selection is drawn from the CLUSTERS. A head and tail
    # measured from the ends of the LINE LIST retains neither when the clusters
    # sit inside the log, which is where a failure normally sits — so the
    # extract contained none of the failure and was identical to the one
    # produced by passing no clusters at all. Every cluster fixture in this
    # file put its clusters at the ends of a six-line list, where selecting
    # from the clusters and from the ends of the line list gave one answer.
    lines = _numbered_log()
    lines[122] = "FAIL share: stdout diverged"
    lines[202] = "FAIL diff: json diverged"
    clusters = {"share": [(120, 124), (200, 204)]}
    out = K.build_scrubbed_extract(
        {"share": lines}, _ctx(), {"share": 12}, clusters=clusters
    )
    assert len(out) <= 12, out
    body = [line for line in out if not line.startswith(("---- ", "[OMITTED:"))]
    assert body == lines[120:125] + lines[200:205], body
    # The discriminating half: the same call with no cluster boundaries keeps
    # the ends of the log and neither marker, which is what the cluster
    # argument was silently producing.
    flat = K.build_scrubbed_extract({"share": lines}, _ctx(), {"share": 12})
    flat_body = [
        line for line in flat if not line.startswith(("---- ", "[OMITTED:"))
    ]
    assert flat_body[0] == "line 0", flat_body
    assert not any("FAIL" in line for line in flat_body), flat_body
    assert out != flat


def test_a_cluster_larger_than_the_budget_is_truncated_around_its_marker():
    # The realistic shape: one marker two thirds of the way into a 300-line
    # log, so `select_failure_windows` returns a single window far larger than
    # the budget. Retaining the window's arbitrary ends drops the marker; the
    # marker is the point, and the forty preceding lines are the context this
    # session's window rewrite exists to keep.
    lines = _numbered_log()
    lines[150] = "FAIL share: stdout diverged"
    windows = K.select_failure_windows(lines)
    assert windows == [
        {"kind": "hard", "marker_index": 150, "start": 110, "end": 299}
    ], windows
    out = K.build_scrubbed_extract(
        {"share": lines}, _ctx(), {"share": 42}, clusters={"share": windows}
    )
    body = [line for line in out if not line.startswith(("---- ", "[OMITTED:"))]
    assert len(out) <= 42
    assert lines[150] in body, body[:3]
    assert body[-1] == lines[150], body[-3:]
    assert body[0] == "line 111", body[:3]
    # And the head of the LOG, which is what the previous rule returned, is
    # nowhere in it.
    assert "line 0" not in body


def test_cluster_indices_must_address_the_lines_they_are_given_with():
    # `select_failure_windows` indexes the ORIGINAL log, so `subject_lines`
    # must be that same list. The alternative reading — indices into the
    # concatenated windows — is silently incompatible, and Task 6 is the first
    # caller, so the mis-wiring has to fail loudly rather than produce a
    # plausible extract from the wrong lines.
    lines = [f"line {i}" for i in range(10)]
    with pytest.raises(ValueError):
        K.build_scrubbed_extract(
            {"share": lines}, _ctx(), {"share": 6}, clusters={"share": [(4, 40)]}
        )
    with pytest.raises(ValueError):
        K.build_scrubbed_extract(
            {"share": lines}, _ctx(), {"share": 6}, clusters={"share": [(-2, 3)]}
        )


# ------------------------------------- every cluster shares the allocation (#1128)


def _marker_log(total, hard=(), supplemental=()):
    """`line {i}` filler with `FAIL: case {i}` / `WARN: case {i}` markers."""
    lines = _numbered_log(total)
    for idx in hard:
        lines[idx] = f"FAIL: case {idx}"
    for idx in supplemental:
        lines[idx] = f"WARN: case {idx}"
    return lines


def _assert_identifiable_markers(lines, indices, kind, ctx):
    """Each marker classifies as `kind` and scrubs to itself, so a retained
    marker is legible and distinct in the output (non-vacuity)."""
    for idx in indices:
        assert K.classify_failure_marker(lines[idx]) == kind, (idx, lines[idx])
        assert K.scrub_line(lines[idx], ctx) == lines[idx], (idx, lines[idx])


def _cluster_block(name, lines, ctx, ranges, omitted):
    """The generic block the #1128 policy specifies: the label, every range
    but the last, one R1 counting `omitted`, then the last range."""
    notice = ("[OMITTED: %d lines outside the retained blocks; "
              "full log retained at logs/%s.log]" % (omitted, name))
    block = [f"---- {name} ----"]
    for start, stop in ranges[:-1]:
        block += [K.scrub_line(lines[idx], ctx) for idx in range(start, stop)]
    block.append(notice)
    if ranges:
        start, stop = ranges[-1]
        block += [K.scrub_line(lines[idx], ctx) for idx in range(start, stop)]
    return block


def test_every_failure_cluster_shares_the_allocation_on_bridge_demand():
    """#1128 T1 (A1, A3, A4). Detects: a middle failure cluster dropped from
    a harness extract while its allocation goes unused (`main` emits 484 of
    600 lines without the middle marker), and a credential inside a newly
    admitted range published unscrubbed."""
    ctx = _ctx()
    lines = _marker_log(1200, hard=(100, 500, 900))
    canary_value = "sk-1128canaryXYZdeadbeef"
    canary = "token=" + canary_value
    lines[470] = canary
    _assert_identifiable_markers(lines, (100, 500, 900), "hard", ctx)
    scrubbed_canary = K.scrub_line(canary, ctx)
    # Non-vacuity: the scrubber really rewrites the planted line.
    assert scrubbed_canary != canary and canary_value not in scrubbed_canary
    out, alloc = _sv_extract("share", lines, ctx)
    assert alloc["share"] == 600
    assert out == _cluster_block(
        "share", lines, ctx, [(60, 259), (460, 659), (860, 1060)], 602)
    assert len(out) == 600
    # The scrubbed form sits at the canary's position: label, 199 lines of
    # the first range, then ten lines into the middle one.
    assert out[1 + 199 + (470 - 460)] == scrubbed_canary
    assert canary_value not in "\n".join(out)
    assert K.validate_export(out, ROOTS) == []
    _bounded, stats = K.bound_extract_lines(out)
    assert not stats["truncated"] and stats["oversized_lines"] == 0


@pytest.mark.parametrize("reverse", [False, True], ids=["log-order", "reversed"])
def test_five_clusters_split_the_body_in_equal_shares(reverse):
    """#1128 T2 (A2, A3). Detects: an over-budget selection that omits a
    representable cluster, wastes allocation, miscounts the omission or
    depends on the order the windows arrive in (`main`: 484 lines, R1 1,118)."""
    ctx = _ctx()
    markers = (100, 400, 700, 1000, 1300)
    lines = _marker_log(1600, hard=markers)
    _assert_identifiable_markers(lines, markers, "hard", ctx)
    windows = K.select_failure_windows(lines, failing=True)
    assert [(w["start"], w["end"]) for w in windows] == [
        (60, 300), (360, 600), (660, 900), (960, 1200), (1260, 1500)]
    if reverse:
        windows = windows[::-1]
    out = K.build_scrubbed_extract(
        {"share": lines}, ctx, {"share": 600}, clusters={"share": windows})
    assert out == _cluster_block(
        "share", lines, ctx,
        [(60, 180), (360, 479), (660, 779), (960, 1080), (1260, 1380)], 1002)
    assert len(out) == 600
    assert K.validate_export(out, ROOTS) == []


@pytest.mark.parametrize("budget,ranges,omitted", [
    (4, [(100, 101), (1300, 1301)], 1598),
    (5, [(100, 101), (1000, 1001), (1300, 1301)], 1597),
])
def test_fewer_body_slots_than_clusters_follow_the_rank_order(budget, ranges, omitted):
    """#1128 T3 (A2). Detects: a tie-break below one line per cluster that is
    not latest, earliest, then newest first."""
    ctx = _ctx()
    lines = _marker_log(1600, hard=(100, 400, 700, 1000, 1300))
    out = K.build_scrubbed_extract(
        {"share": lines}, ctx, {"share": budget},
        clusters={"share": K.select_failure_windows(lines, failing=True)})
    assert out == _cluster_block("share", lines, ctx, ranges, omitted)
    assert len(out) == budget


def test_the_marker_less_fallback_keeps_the_logs_last_lines():
    """#1128 T4 (A6). Detects: the marker-less fallback's tail window cut from
    its opening, losing the log's last lines that `main` keeps, or its head
    window dropped whole (`main`: R1 800, `[800,1000)`)."""
    ctx = _ctx()
    lines = _numbered_log(1000)
    windows = K.select_failure_windows(lines, failing=True)
    assert [(w["start"], w["end"], w["marker_index"]) for w in windows] == [
        (0, 39, None), (800, 999, None)]
    out = K.build_scrubbed_extract(
        {"share": lines}, ctx, {"share": 222}, clusters={"share": windows})
    assert out == _cluster_block("share", lines, ctx, [(0, 40), (820, 1000)], 780)
    assert len(out) == 222


def test_a_warning_cluster_takes_only_what_the_failures_leave():
    """#1128 T5(a) (A7, D2). Detects: supplemental context displacing a
    failure cluster inside the block (`main` keeps the warning cluster whole
    and drops the middle failure)."""
    ctx = _ctx()
    lines = _marker_log(1200, hard=(100, 500), supplemental=(900,))
    _assert_identifiable_markers(lines, (100, 500), "hard", ctx)
    _assert_identifiable_markers(lines, (900,), "supplemental", ctx)
    out, alloc = _sv_extract("share", lines, ctx)
    assert alloc["share"] == 600
    assert out == _cluster_block(
        "share", lines, ctx, [(60, 301), (460, 701), (860, 976)], 602)
    assert len(out) == 600


def test_body_slots_are_ranked_within_each_tier():
    """#1128 T5(b) (D1, D2). Detects: global ranks filtered by kind (which
    give `[281,282)`, `[521,523)`, `[762,764)`) instead of tier-relative ranks,
    or a supplemental cluster served before the hard tier is."""
    ctx = _ctx()
    lines = _marker_log(1205, hard=(281, 522, 763), supplemental=(40, 1004))
    _assert_identifiable_markers(lines, (281, 522, 763), "hard", ctx)
    _assert_identifiable_markers(lines, (40, 1004), "supplemental", ctx)
    windows = K.select_failure_windows(lines, failing=True)
    assert [(w["start"], w["end"], w["kind"]) for w in windows] == [
        (0, 240, "supplemental"), (241, 481, "hard"), (482, 722, "hard"),
        (723, 963, "hard"), (964, 1204, "supplemental")]
    out = K.build_scrubbed_extract(
        {"share": lines}, ctx, {"share": 7}, clusters={"share": windows})
    assert out == _cluster_block(
        "share", lines, ctx, [(280, 282), (522, 523), (762, 764)], 1200)
    assert len(out) == 7


def test_a_warning_opened_hard_cluster_is_cut_around_its_failure():
    """#1128 T5(c) (A7, D3). Detects: a hard cluster merged from a `WARN:`
    and a later `FAIL` represented only by its warnings, its failure lost."""
    ctx = _ctx()
    fails, warns = (300, 1000, 1700), (100, 800, 1500)
    lines = _marker_log(2000, hard=fails, supplemental=warns)
    _assert_identifiable_markers(lines, fails, "hard", ctx)
    _assert_identifiable_markers(lines, warns, "supplemental", ctx)
    windows = K.select_failure_windows(lines, failing=True)
    assert [(w["start"], w["end"], w["marker_index"], w["kind"])
            for w in windows] == [(60, 500, 100, "hard"),
                                  (760, 1200, 800, "hard"),
                                  (1460, 1900, 1500, "hard")]
    out, alloc = _sv_extract("share", lines, ctx)
    assert alloc["share"] == 600
    assert out == _cluster_block(
        "share", lines, ctx, [(260, 459), (960, 1159), (1660, 1860)], 1402)
    for idx in fails:
        assert lines[idx] in out, idx
    assert len(out) == 600


def test_an_anchored_cut_near_a_clusters_end_stays_inside_it():
    """#1128 T5(c), end clamp. Detects: an anchored cut that starts its share
    at the anchor's context without clamping it to the record, so it runs
    past the record's end into lines no cluster holds and drops the record's
    own opening. `WARN:` at 100 and 800 with `FAIL` at 300 and 1,000 in 1,400
    lines give the hard records (60,500) and (760,1200), 441 lines each; the
    bridge's demand gives allocation 600 (body 598, shares 299 and 299). Each
    anchor sits 240 lines in, so the 40-line context would start the cut at
    260 and 960, past `end + 1 - share` (202 and 902): the clamped cuts are
    `[202,501)` and `[902,1201)`, R1(802); unclamped they would be
    `[260,559)` and `[960,1259)`."""
    ctx = _ctx()
    fails, warns = (300, 1000), (100, 800)
    lines = _marker_log(1400, hard=fails, supplemental=warns)
    _assert_identifiable_markers(lines, fails, "hard", ctx)
    _assert_identifiable_markers(lines, warns, "supplemental", ctx)
    windows = K.select_failure_windows(lines, failing=True)
    assert [(w["start"], w["end"], w["kind"]) for w in windows] == [
        (60, 500, "hard"), (760, 1200, "hard")]
    out, alloc = _sv_extract("share", lines, ctx)
    assert alloc["share"] == 600
    assert out == _cluster_block(
        "share", lines, ctx, [(202, 501), (902, 1201)], 802)
    for idx in fails:
        assert lines[idx] in out, idx
    assert len(out) == 600


_T5D_ENTRIES = [
    (10, 50), (40, 80), (81, 90),
    {"start": 100, "end": 120, "marker_index": None},
    {"start": 100, "end": 120, "marker_index": 110, "kind": "supplemental"},
]


def test_overlapping_and_tied_clusters_are_coalesced_into_records():
    """#1128 T5(d) (D2, D8). Detects: an overlap charged twice, adjacent
    spans merged, a merged record losing its hard kind (a supplemental merge
    would render lines 10, 81 and 82 at allocation 5, in either tied input
    order), the recorded marker depending on input order, a marker outside
    its own span kept, a present-but-None `kind` read as hard, R1 counting
    the body instead of the retained lines when the records are shorter than
    the body, and the `TypeError` `main` raises on two tied bounds whose
    markers are None and an integer."""
    ctx = _ctx()
    lines = _numbered_log(200)
    assert K.normalize_clusters(_T5D_ENTRIES, len(lines)) == [
        (10, 80, None), (81, 90, None), (100, 120, 110)]
    out = K.build_scrubbed_extract(
        {"share": lines}, ctx, {"share": 104}, clusters={"share": _T5D_ENTRIES})
    assert out == _cluster_block(
        "share", lines, ctx, [(10, 81), (81, 91), (100, 121)], 98)
    assert len(out) == 104
    # An allocation larger than the records' 102 lines retains them whole,
    # and R1 counts the source lines outside the RETAINED ranges (98), not
    # those outside a body of 148 (which would say 52).
    out = K.build_scrubbed_extract(
        {"share": lines}, ctx, {"share": 150}, clusters={"share": _T5D_ENTRIES})
    assert out == _cluster_block(
        "share", lines, ctx, [(10, 81), (81, 91), (100, 121)], 98)
    assert len(out) == 104
    # The merged record is hard whichever tied entry comes first: with the
    # supplemental entry ahead of the hard one, a merge that kept only the
    # first entry's kind would render lines 10, 81 and 82.
    supplemental_first = _T5D_ENTRIES[:3] + _T5D_ENTRIES[:2:-1]
    assert supplemental_first[3].get("kind") == "supplemental"
    for entries in (_T5D_ENTRIES, supplemental_first):
        out = K.build_scrubbed_extract(
            {"share": lines}, ctx, {"share": 5}, clusters={"share": entries})
        assert out == _cluster_block(
            "share", lines, ctx, [(10, 11), (81, 82), (110, 111)], 197)
    # A marker outside its own entry's span is recorded as None.
    assert K.normalize_clusters(
        [{"start": 130, "end": 140, "marker_index": 150},
         {"start": 150, "end": 160, "marker_index": 120}], len(lines)) == [
        (130, 140, None), (150, 160, None)]
    # A `kind` that is present but None is supplemental (only an absent kind
    # or "hard" is hard), so at one body slot the hard record (10,20) takes
    # it; a None kind read as hard would rank the later record first, line 30.
    out = K.build_scrubbed_extract(
        {"share": lines}, ctx, {"share": 3},
        clusters={"share": [(10, 20), {"start": 30, "end": 40, "kind": None}]})
    assert out == _cluster_block("share", lines, ctx, [(10, 11)], 199)
    later = {"start": 100, "end": 120, "marker_index": 115}
    for entries in (_T5D_ENTRIES + [later],
                    _T5D_ENTRIES[:3] + [later] + _T5D_ENTRIES[3:]):
        assert K.normalize_clusters(entries, len(lines))[-1] == (100, 120, 110)
        out = K.build_scrubbed_extract(
            {"share": lines}, ctx, {"share": 5}, clusters={"share": entries})
        assert out[-1] == lines[110], out


def test_the_bounding_step_holds_both_ceilings_over_a_larger_selection():
    """#1128 T7 (A2). Detects: a bounding-step result past either byte
    ceiling when the newly selected middle range carries long lines (the
    section 9 residual: the cut then removes the latest cluster)."""
    ctx = _ctx()
    lines = _marker_log(1200, hard=(100, 500, 900))
    rule = "-" * 3000
    for idx in range(460, 659):
        if idx != 500:
            lines[idx] = rule
    oversized = "-" * (K.MAX_LINE_BYTES + 904)
    lines[200] = oversized  # inside the retained first range [60,259)
    # Non-vacuity: the scrubber preserves both, so the bytes reach the bound.
    assert K.scrub_line(rule, ctx) == rule
    assert K.scrub_line(oversized, ctx) == oversized
    out, alloc = _sv_extract("share", lines, ctx)
    assert alloc["share"] == 600 and len(out) == 600
    assert oversized in out
    assert sum(len(line.encode()) + 1 for line in out) > K.MAX_TOTAL_BYTES
    bounded, stats = K.bound_extract_lines(out)
    assert stats["truncated"]
    assert stats["oversized_lines"] == 1 and K.OVERSIZED_PLACEHOLDER in bounded
    assert all(len(line.encode()) <= K.MAX_LINE_BYTES for line in bounded)
    assert sum(len(line.encode()) + 1 for line in bounded) <= K.MAX_TOTAL_BYTES
    assert bounded[-1].startswith("[TRUNCATED: ")


def test_six_hundred_clusters_at_the_real_cap_keep_the_ranked_markers():
    """#1128 T8 (A2, A3). Detects: an allocation too small for every cluster
    choosing other than the ranked clusters (latest, earliest, then newest
    first), a cluster represented by a line other than its failure, or a
    miscounted omission, at the real 600-line per-subject cap."""
    ctx = _ctx()
    markers = [40 + 241 * i for i in range(599)]
    lines = _marker_log(599 * 241, hard=markers)
    assert len(lines) == 144359
    _assert_identifiable_markers(lines, markers, "hard", ctx)
    out, alloc = _sv_extract("share", lines, ctx)
    assert alloc["share"] == 600
    kept = [markers[0]] + markers[2:598] + [markers[598]]
    assert out == _cluster_block(
        "share", lines, ctx, [(idx, idx + 1) for idx in kept], 143761)
    assert len(out) == 600
    assert K.validate_export(out, ROOTS) == []


def test_the_fixed_traceback_banner_survives():
    # A literal with no free field, so retaining it costs nothing and makes
    # the frames that follow readable.
    banner = "Traceback (most recent call last):"
    assert K.scrub_line(banner, _ctx()) == banner


# ------------------------------------------------ provenance, not linguistics

# Production-shaped text that no secret pattern matches and that is lexically
# indistinguishable from this repository's own identifiers. `case-floor-unmet`
# and `acme-holdings-billing` have the same shape, so no rule about how text
# LOOKS can separate them; only a rule about where it CAME FROM can.
PRODUCTION_SHAPED = (
    "FAIL project: -Users-testuser-work-acme-holdings-billing",
    "RECONCILE FAIL account_scope acme-holdings-billing: mismatch",
    "FAIL share: branch feat-acme-merger-q3-pricing diverged",
    "cwd -Users-testuser-clients-acme-2026-merger",
    "row 3 acme holdings billing 4211",
    "----------- Q3 revenue missed plan -----------",
    "--- acme-holdings-billing",
)


@pytest.mark.parametrize("line", PRODUCTION_SHAPED)
def test_text_outside_the_repositorys_vocabulary_does_not_survive(line):
    # Non-vacuity, asserted against the carrier: the words that must not
    # survive really are in the input, and really are not vouched for.
    unvouched = [
        word for word in re.findall(r"[A-Za-z]+", line)
        if word.lower() not in KNOWN_TOKENS
    ]
    assert unvouched, line
    out = K.scrub_line(line, _ctx())
    for word in unvouched:
        assert word not in out, (word, out)


# Two shape rules used to exempt a token from the vocabulary check entirely, so
# each of these came back byte-identical with the validator reporting nothing.
# A rule about how a token LOOKS cannot separate `q3` from `acme2026`, or
# `acme-holdings/` from a path, which is the whole content of the module's own
# "PROVENANCE, not linguistics" docstring.
SHAPE_EXEMPTION_BYPASS = (
    # Digit adjacency: any maximal letter run touching a digit was exempt.
    "FAIL project: acme2026",
    "FAIL project: acme2026merger",
    "FAIL share: 2acme",
    "RECONCILE FAIL acme3: mismatch",
    "line 3 acme2 holdings3 billing4 4211",
    # A chunk carrying a slash was skipped on the assumption that
    # `_substitute_paths` had already decided about it. A single segment with a
    # trailing slash matches neither path rule, so nothing had decided about it
    # at all — and `ls -d`, `find -type d`, `rsync` and `cwd` all emit that shape.
    "FAIL project: acme-holdings/",
    "logs acme-holdings-billing/",
)


@pytest.mark.parametrize("line", SHAPE_EXEMPTION_BYPASS)
def test_no_shape_rule_exempts_a_token_from_the_vocabulary(line):
    # Non-vacuity, asserted against the carrier: the words that must not
    # survive really are in the input, and really are not vouched for.
    unvouched = [
        word for word in re.findall(r"[A-Za-z]+", line)
        if word.lower() not in KNOWN_TOKENS
    ]
    assert unvouched, line
    out = K.scrub_line(line, _ctx())
    for word in unvouched:
        assert word not in out, (word, out)


def test_unknown_vocabulary_reports_a_digit_adjacent_word():
    # The kernel-level statement of the same defect: the transformer's decision
    # rests on this list, and the list was empty for every one of these.
    assert K.unknown_vocabulary("acme2026merger", _ctx()) == ["acme", "merger"]
    assert K.unknown_vocabulary("2acme", _ctx()) == ["acme"]
    assert K.unknown_vocabulary("acme-holdings/", _ctx()) == ["acme", "holdings"]


def test_a_dash_encoded_project_directory_does_not_survive():
    # The decisive case. `~/.claude/projects/` names are dash-encoded absolute
    # paths, so root substitution finds no prefix to replace, the absolute-path
    # rule finds no slash, and a linguistic rule finds no isolated words.
    # `bin/cctally-reconcile-test` reads that estate, which is why a marker's
    # suffix is untrusted in the first place.
    encoded = "-Users-testuser-work-acme-holdings-billing"
    line = f"FAIL project: {encoded}"
    assert encoded in line
    out = K.scrub_line(line, _ctx())
    assert out.startswith("FAIL")
    assert "acme" not in out, out
    assert "holdings" not in out, out


def test_numbers_units_and_placeholders_need_no_vocabulary_entry():
    # Numbers and this kernel's own placeholders carry no words to vouch for. A
    # unit does, and is registered in the vocabulary rather than exempted by
    # its shape — see `test_no_shape_rule_exempts_a_token_from_the_vocabulary`
    # for what the shape rule admitted along with `48s`.
    for safe in [
        "[ 38/56] PASS  diff  340 cases  48s",
        "Timing: total=1054s  shell-pool=548s  pytest=506s",
        "FAIL: dedup <home><path>",
    ]:
        assert K.scrub_line(safe, _ctx()) == safe, safe


def test_an_em_dash_alone_does_not_redact_a_vouched_line():
    # The estate writes em dashes in its own generated diagnostics, so a
    # character class that excluded them redacted those lines for the
    # punctuation alone — before the vocabulary check had any say, which means
    # registering every word in the line would not have made it legible.
    line = "FAIL diff: stdout diverged — 3 cases"
    assert "—" in line
    assert K.unknown_vocabulary(line, _ctx()) == []
    assert K.scrub_line(line, _ctx()) == line
    # And the punctuation buys nothing on its own: an unvouched word beside it
    # is still redacted, so this is not a hole the dash opened.
    assert K.scrub_line("FAIL diff: acme — 3 cases", _ctx()) == (
        f"FAIL {K.UNCLASSIFIED_DETAIL}"
    )


def test_the_vocabulary_check_fails_closed_with_no_known_tokens():
    # Same contract as `is_public_path`: with nothing injected, nothing is
    # vouched for, so the published tree redacts rather than discloses.
    bare = K.ScrubContext(roots={"home": "/Users/testuser"})
    assert bare.token_is_known("diff") is False
    line = "FAIL diff: stdout diverged"
    assert K.scrub_line(line, _ctx()) == line, "the premise: vouched text survives"
    assert K.scrub_line(line, bare) != line


def test_a_repo_relative_path_is_not_re_judged_as_vocabulary():
    # A path already has its own provenance rule. Re-judging its segments as
    # words would redact exactly the public paths the predicate admitted.
    ctx = _ctx(is_public_path=lambda p: p == "bin/cctally-review-public-mirror-diff")
    out = K.scrub_line("bin/cctally-review-public-mirror-diff:12: FAIL", ctx)
    assert out == "bin/cctally-review-public-mirror-diff:12: FAIL", out


# ------------------------------------------------------------ the section rule


@pytest.mark.parametrize("line,secret", [
    ("---- the client hated the numbers ----", "the client hated the numbers"),
    ("----------- Q3 revenue missed plan -----------", "revenue missed plan"),
    ("---- acme holdings billing 4211 ----", "acme holdings billing"),
])
def test_a_section_rules_body_is_a_free_field_and_is_scrubbed(line, secret):
    # The body was a 120-character free-text window returned byte for byte on
    # the strength of the dashes around it.
    assert secret in line
    out = K.scrub_line(line, _ctx())
    assert secret not in out, out
    assert K.validate_export([out], ROOTS) == [], out


def test_a_section_rule_the_aggregator_emits_still_reads_as_one():
    # The rebuild must not cost the estate its own section headers.
    for safe in ["---- share FAIL details ----",
                 "---- cctally-diff-test FAIL details ----"]:
        assert K.scrub_line(safe, _ctx()) == safe, safe


def test_two_leading_dashes_do_not_buy_a_diff_payload_an_exemption():
    # Same content, opposite outcomes, decided by two leading dashes: the
    # verbatim tier was consulted before the diff-payload rule, so a removed
    # line whose content began with dashes skipped the provenance rule.
    bare = "-acme merger closes q3"
    dashed = "--- acme merger closes q3 --"
    assert "acme" in bare and "acme" in dashed
    assert "acme" not in K.scrub_line(bare, _ctx())
    assert "acme" not in K.scrub_line(dashed, _ctx())


def test_a_placeholder_shaped_production_token_is_not_exempt():
    # `unknown_vocabulary` used to re-discover placeholders in the FINISHED
    # text by shape, so a token that arrived already shaped like one inherited
    # the exemption and its words were never judged at all. Only text this
    # module itself wrote, at the position it wrote it, is exempt now.
    line = "FAIL diff: <acme-holdings> diverged"
    assert "<acme-holdings>" in line
    out = K.scrub_line(line, _ctx())
    assert "acme" not in out, out
    assert "holdings" not in out, out


def test_a_placeholder_the_vocabulary_vouches_for_still_survives():
    # The control for the case above. The rule is provenance, not a blanket
    # ban on angle brackets: `<path>` survives because `path` is a registered
    # word, and a suite that redacted both would be safe and useless.
    line = "FAIL diff: <path> diverged"
    assert K.scrub_line(line, _ctx()) == line


def test_a_substituted_root_is_exempt_at_the_position_it_was_written():
    # The exemption comes from the reduction MEASURING where it wrote, so a
    # home root really is substituted and its placeholder really is skipped
    # by the word check rather than re-derived from the output.
    raw = "FAIL: dedup /Users/testuser/.claude/projects/x/a.jsonl"
    assert "/Users/testuser" in raw
    out = K.scrub_line(raw, _ctx())
    assert "/Users/testuser" not in out
    assert "<home>" in out, out


@pytest.mark.parametrize(
    "word", ["\u043a\u043b\u0438\u0435\u043d\u0442", "\u9867\u5ba2",
             "\u03c0\u03b5\u03bb\u03ac\u03c4\u03b7\u03c2"]
)
def test_a_non_latin_word_is_judged_like_any_other(word):
    # `_WORD_RUN_RE` matched Latin letters only while `_SAFE_LINE_RE` admits
    # Unicode `\w`, so default-deny was INVERTED for every non-Latin script:
    # the line matched no word run, nothing was found unknown, and it came
    # back byte for byte.
    line = f"FAIL diff: {word} diverged"
    assert word in line
    out = K.scrub_line(line, _ctx())
    assert word not in out, out


def test_a_non_latin_word_is_reached_only_because_the_line_looks_ordinary():
    # Non-vacuity: the redaction above is the vocabulary check, not the
    # character-class check rejecting the line before it is ever reached.
    line = "FAIL diff: \u043a\u043b\u0438\u0435\u043d\u0442 diverged"
    assert K._SAFE_LINE_RE.match("\u043a\u043b\u0438\u0435\u043d\u0442")
    # Exactly one word is unknown, and it is the non-Latin one: the Latin
    # words around it are registered, so the line reaches the vocabulary check
    # and is redacted for the word the old rule could not even see.
    assert K.unknown_vocabulary(line, _ctx()) == [
        "\u043a\u043b\u0438\u0435\u043d\u0442"
    ]


def test_a_diff_header_naming_something_that_is_not_a_path_is_redacted():
    # `_DIFF_HEADER_RE` returned its first token verbatim, so an unrecognised
    # single token rode out on the header marker's authority.
    line = "--- acme-holdings-billing"
    assert "acme-holdings-billing" in line
    out = K.scrub_line(line, _ctx())
    assert "acme" not in out, out
    # The header form itself still works for something that IS a path.
    ctx = _ctx(is_public_path=lambda p: p == "tests/fixtures/diff/expected.txt")
    assert K.scrub_line("--- tests/fixtures/diff/expected.txt", ctx) == (
        "--- tests/fixtures/diff/expected.txt"
    )
    assert K.scrub_line("--- <path>", _ctx()) == "--- <path>"


# --------------------------------------------- repository-relative paths (P1-4)


@pytest.mark.parametrize("path", [
    ".hooks-example/matcher.py",
    ".state-example/notes.md",
    "scripts-example/deploy.sh",
    "packaging-example/Formula/example.rb",
    "service-example/worker/index.js",
])
def test_every_repo_relative_path_routes_through_the_predicate(path):
    # The rule was an enumeration of five known-public top-level directories —
    # bin, tests, docs, dashboard and .github — so everything outside it was
    # emitted verbatim. Inverted: any `<segment>/<segment>` token is a path,
    # and a path is disclosed only when the predicate says so.
    #
    # The samples are deliberately SYNTHETIC. This file is published, and a
    # public test that names a real mirror-private path breaks the published
    # suite, which `tests/test_public_test_dep_closure.py` exists to catch. The
    # rule under test is structural, so a synthetic segment exercises it
    # exactly as a real one would.
    line = f"FAIL: {path} missing"
    assert path in line
    out = K.scrub_line(line, _ctx())
    assert path not in out, out
    assert "<path>" in out, out
    allowed = _ctx(is_public_path=lambda candidate: candidate == path)
    assert path in K.scrub_line(line, allowed)


def test_the_inverted_path_rule_does_not_read_a_ratio_as_a_path():
    # `38/56` is two numbers, not a path. Requiring a letter in the final
    # segment is what keeps a progress counter out of the path rule.
    assert K.scrub_line("[ 38/56] PASS  diff  340 cases  48s", _ctx()) == (
        "[ 38/56] PASS  diff  340 cases  48s"
    )


# ------------------------------------------------------ the independent validator

ROOTS = {"home": "/Users/testuser", "repo": "/repo", "tmp": "/tmp"}


# The exact bytes `bin/_lib-golden-diff.sh` emits — the shared chokepoint every
# fixture harness compares through — plus the indentation-only lines that fill
# pytest and diff output. Rejecting any of these leaves no export file at all
# on essentially every real failing run, which is the deliverable being absent
# exactly when it is needed.
GOLDEN_DIFF_LITERALS = (
    "FAIL diff: stdout diverged",
    "FAIL share: json diverged",
    "FAIL forecast: stderr diverged",
    "FAIL project: stdout diverged (diff error rc=2 — harness IO trouble, "
    "not a content diff)",
    "FAIL statusline: json diverged (mktemp failed under <tmp>)",
    "    ",
    "        ",
    "",
)


@pytest.mark.parametrize("line", GOLDEN_DIFF_LITERALS)
def test_the_validator_accepts_the_canonical_failure_line(line):
    # A validator false positive removes this canonical failure line, so it is
    # an availability failure rather than a conservative success.
    scrubbed = K.scrub_line(line, _ctx())
    assert K.validate_export([scrubbed], ROOTS) == [], (line, scrubbed)


def test_the_validator_accepts_every_shape_f1_taught_the_transformer_to_keep():
    # The four newly retained shapes, driven through the transformer so the
    # test cannot pass against bytes the transformer never emits.
    emitted = [
        K.scrub_line(line, _ctx(is_public_path=lambda candidate: True))
        for line in [
            "FAILED tests/x.py::test_y - TimeoutError: timed out",
            "  FAILED tests/x.py::test_y - TimeoutError: timed out",
            "FAILED tests/x.py::test_y[acme_private_token] - ValueError: bad",
            "E   TimeoutError: timed out",
            "1 failed, 100 passed, 3 skipped in 45.67s",
            "=========== 1 failed, 100 passed in 12.34s ===========",
            "==== 1 failed, 340 passed, 3 skipped in 506.20s (0:08:26) ====",
        ]
    ]
    assert K.validate_export(emitted, ROOTS) == [], emitted


def test_validator_refuses_a_parameter_value_the_transformer_would_leak():
    assert K.validate_export(
        ["FAILED tests/x.py::test_y[acme_private_token] - ValueError: boom"])


@pytest.mark.parametrize("leaked", [
    "FAILED <path>::test_reason[elapsed_hours<24-less",
    "FAILED tests/x.py::test_reason[elapsed_hours<24-less",
    "  ERROR <path>::test_y[the client hated the quarterly",
])
def test_validator_refuses_an_unterminated_parameter_span(leaked):
    # The measured leak: a truncated capture leaves a span with no closing
    # bracket, which the previous leg required and therefore never judged.
    violations = K.validate_export([leaked], ROOTS)
    assert [v["reason"] for v in violations] == ["unnormalized-parameter"], (
        leaked, violations)


@pytest.mark.parametrize("ctx_name", ("closed", "open"))
def test_a_closing_bracket_before_the_opening_one_is_normalized(ctx_name):
    # The node group's `[^\s\[]+` excludes `[` and admits `]`, so a name whose
    # FIRST bracket closes reached the normalizer intact — the normalizer
    # fired only on `[` — and `]leak` was published. pytest cannot emit this
    # name, but the rule is that no fragment of a parameter id is ever
    # retained, and a member of that class the rule does not reach is a hole.
    ctx = _closed_ctx() if ctx_name == "closed" else _open_ctx()
    out = K.scrub_line("FAILED tests/x.py::test_y]leak[", ctx)
    assert "leak" not in out, out
    assert "[<param>]" in out, out
    assert K.validate_export([out], ROOTS) == [], out


def test_validator_refuses_a_node_name_whose_bracket_closes_first():
    # The validator's own half of the same hole: `rest.find("[")` returned -1,
    # so the leg did not judge the line either.
    violations = K.validate_export(["FAILED <path>::test_y]leak"], ROOTS)
    assert [v["reason"] for v in violations] == ["unnormalized-parameter"], violations


@pytest.mark.parametrize("line", [
    "note: see foo::bar[baz]",
    "[cctally-test-all] pool::worker[3] finished",
])
def test_the_validator_does_not_judge_a_span_that_is_not_a_node_id(line):
    # `unnormalized-parameter` is a structural reason, so a false positive
    # here costs one redacted line rather than the whole file — but the line
    # it redacts is one an operator needs, and a leg that judges spans it was
    # never meant to reach is wrong however cheaply it fails. The leg judges a
    # pytest node identifier, not every `::…[…]` span on every line.
    assert K.validate_export([line], ROOTS) == [], line


def test_validator_refuses_trailing_prose_after_the_exception():
    assert K.validate_export(
        ["FAILED <path>::test_y - ValueError: [REDACTED: exception message] on host alpha"])


def test_validator_refuses_an_unknown_counter_word():
    assert K.validate_export(["1 failed, 100 sprocketed in 45.67s"])


@pytest.mark.parametrize("line", [
    # Both measured against the shipped kernel. The transformer redacts each
    # of them correctly today, so these are the BACKSTOP being blind, not a
    # live leak: the leg restated the transformer's end-anchored shape, so a
    # line that differed in the shape dimension was never judged at all.
    "1 failed, 100 passed in 45.67s -- on host alpha",
    "1 failed, 100 passed in 45.67s (1:01:01) === SECRET",
])
def test_validator_refuses_a_foreign_token_on_a_counters_line(line):
    violations = K.validate_export([line], ROOTS)
    assert [v["reason"] for v in violations] == ["unknown-counter-word"], (
        line, violations)


def test_validator_refuses_a_counters_line_that_lost_its_leading_anchor():
    # Measured against the shipped transformer by removing its leading
    # `^\s*=*\s*` anchor: it emitted this line and the validator said nothing,
    # because the leg's trigger restated that same anchor character for
    # character. The trigger now also fires on a counter pair plus the
    # `in <duration>` tail, wherever on the line they appear.
    line = "acme-holdings-billing 1 failed, 100 passed in 45.67s"
    violations = K.validate_export([line], ROOTS)
    assert [v["reason"] for v in violations] == ["unknown-counter-word"], violations


def test_the_counters_leg_does_not_judge_a_progress_line_that_carries_a_count():
    # The reason the trigger is not simply "a counter pair appears anywhere".
    # The aggregator prints this line for every harness on every run, and it
    # carries `3 failed`; judging it against pytest's closed vocabulary would
    # redact the progress line out of every extract.
    line = "[ 12/56] FAIL  share             product      3 failed   112s"
    assert K.validate_export([line], ROOTS) == [], line


def test_the_counters_leg_does_not_judge_a_line_that_merely_counts_something():
    # The extract's own header and the retention notice both carry a
    # counter-shaped token. Judging every such line against pytest's closed
    # vocabulary would refuse the whole export on essentially every run.
    lines = [
        "[cctally-test-all] run r-1: sanitized failure extract over 3 subjects",
        "EVIDENCE EVICTED: 5 runs, 1024 bytes (2 pass, 3 fail); "
        "reasons: age; 1 coverage gaps",
        "[cctally-test-all] evidence coverage is degraded: 3 gaps across "
        "12 retained runs",
        # The orphan-only and combined forms of the same notice, which reach
        # the extract HEADER through `EV_COVERAGE_NOTE` and are therefore
        # validated rather than scrubbed.
        "[cctally-test-all] evidence coverage is degraded: 1 orphan directory "
        "with no readable manifest across 12 retained runs",
        "[cctally-test-all] evidence coverage is degraded: 3 gaps and "
        "2 orphan directories with no readable manifest across 12 retained runs",
        "[OMITTED: 42 lines outside the retained blocks; "
        "full log retained at logs/share.log]",
    ]
    assert K.validate_export(lines, ROOTS) == []


# Inputs that reach the transformer's gutter rule with another gutter inside
# them AND really come out with both gutters. `FormattedExcinfo.get_source`
# prefixes every line of a multi-line assertion message with `E `, and this
# repository's own meta-tests embed a captured inner pytest run in an
# assertion message, so the outer run's log really does carry
# `E       E   assert …`.
#
# Every member must double under BOTH contexts — see the non-vacuity twin.
# The corpus previously mixed doubling and collapsing inputs, and the twin
# asked only that ONE member double, which the assert forms satisfy
# trivially; twelve of the twenty parameter combinations therefore asserted
# something about a line with a single gutter, and the corpus could have
# drifted to all-collapsing without the twin noticing.
DOUBLED_GUTTER_INPUTS = (
    "E   E   assert 1 == 2",
    "  E   E   assert record[0] == 1",
    "E       E   assert 2 + 2 == 5",
    "E   E   raise ValueError",
)

# Inputs whose inner gutter the transformer COLLAPSES: the body classifies as
# nothing on its own terms, so the non-recursion guard treats the inner `E `
# as ordinary content and the whole body is redacted behind one gutter. These
# are the shapes the doubled corpus above must NOT contain, kept because the
# collapse itself is the behaviour under test.
COLLAPSED_GUTTER_INPUTS = (
    "E   E   share diverged",
    "E   E   SECRET PAYLOAD",
    "E   E   E   assert 1 == 2",
    "E   E   1 failed, 2 passed in 3.21s",
    "E   E   FAILED tests/x.py::test_y[abc]",
    "E   E   ValueError: boom",
)

# A SINGLE `E ` gutter wrapping pytest's own counters line, which the
# transformer retains WHOLE: the gutter rule strips `E `, the body matches the
# counters rule, and the line comes back byte for byte. The validator's
# counters leg then judged the `E` against pytest's closed counter vocabulary
# and refused it — a leg refusing correct transformer output, the third such
# false positive in #630 S1 and the same fault that got the nested-gutter leg
# withdrawn.
#
# Reachable with today's estate: `tests/test_isolation_contract.py` runs a
# nested `python3 -m pytest -q` and puts `proc.stdout` in its assertion
# message, so a failure writes the nested run's summary into the outer log as
# `E         1 failed in 0.42s` — the single most diagnostic line there is.
SINGLE_GUTTER_COUNTERS_INPUTS = (
    "E         1 failed in 0.42s",
    "E   1 failed, 2 passed in 3.21s",
    "  E   3 passed in 1.00s",
    "E       1 failed, 100 passed in 45.67s (0:01:01)",
)


@pytest.mark.parametrize("raw", DOUBLED_GUTTER_INPUTS + COLLAPSED_GUTTER_INPUTS
                         + SINGLE_GUTTER_COUNTERS_INPUTS)
@pytest.mark.parametrize("permissive", [False, True])
def test_the_validator_accepts_every_gutter_the_transformer_emits(
    raw, permissive
):
    """The transformer decides; the validator must not refuse what it decided.

    Written by DRIVING the transformer rather than by hand-writing the
    validator's input, which is exactly what the withdrawn `nested-gutter`
    leg's own test failed to do: it fed the validator `E   E   SECRET
    PAYLOAD`, a string the transformer redacts, so the false-positive branch
    was never exercised and a leg that refused correct output shipped.

    A refusal here is not a cosmetic defect. It flags a line the transformer
    published on purpose, and it costs that line's bytes on every surface.
    """
    ctx = _ctx() if permissive else _closed_ctx()
    emitted = K.scrub_line(raw, ctx)
    assert K.validate_export([emitted], ROOTS) == [], (raw, emitted)


@pytest.mark.parametrize("raw", DOUBLED_GUTTER_INPUTS)
@pytest.mark.parametrize("permissive", [False, True])
def test_every_doubled_gutter_input_really_doubles(raw, permissive):
    """Non-vacuity for the acceptance test above, member by member.

    Asserted per member rather than over the corpus as a whole. A twin that
    asks only whether SOME member doubles cannot see a member that stopped,
    and six of the ten members had stopped without the twin failing.
    """
    ctx = _ctx() if permissive else _closed_ctx()
    emitted = K.scrub_line(raw, ctx)
    assert re.match(r"^\s*E\s+E\s+\S", emitted), (raw, emitted)


@pytest.mark.parametrize("raw", COLLAPSED_GUTTER_INPUTS)
@pytest.mark.parametrize("permissive", [False, True])
def test_every_collapsed_gutter_input_really_collapses(raw, permissive):
    """The complement, so a member cannot silently move between the corpora."""
    ctx = _ctx() if permissive else _closed_ctx()
    emitted = K.scrub_line(raw, ctx)
    assert not re.match(r"^\s*E\s+E\s+\S", emitted), (raw, emitted)
    assert K.UNCLASSIFIED_PLACEHOLDER in emitted, (raw, emitted)


@pytest.mark.parametrize("raw", SINGLE_GUTTER_COUNTERS_INPUTS)
@pytest.mark.parametrize("permissive", [False, True])
def test_a_gutter_wrapped_counters_line_is_retained_whole(raw, permissive):
    """Non-vacuity: these really are retained byte for byte, so a refusal of
    the emitted line is a refusal of the raw one."""
    ctx = _ctx() if permissive else _closed_ctx()
    assert K.scrub_line(raw, ctx) == raw, raw


# A gutter-wrapped line that OPENS with an integer but is not a summary. The
# counters leg must not reach these. Dropping the gutter before the trigger
# rather than only before the refusal scan let `_counters_opening` see a body
# it could never reach before, and every one of these fired the leg — a help
# table's exit-code row is the measured case, and `cctally-dedup-audit --help`
# really does print one. The cost was one redacted line rather than the whole
# export, because `unknown-counter-word` is a structural reason, which is the
# per-line degradation doing its job; the line is still one an operator needs.
#
# Every member is built from words THIS FILE's vocabulary vouches for, because
# the case only exists where the transformer retains the line: under the
# fail-closed context the gutter body is unvouched and the line is redacted,
# so the validator never sees it and there is nothing to get wrong. A first
# version of this corpus used a real help table's `2  usage error`, which the
# repository vocabulary vouches for and this fixture's does not — every
# parametrization skipped, and the guard below is what caught it.
GUTTERED_NON_COUNTERS_INPUTS = (
    "E   3 harness logs",
    "E   2  shell pool",
    "E       3 golden mismatch",
    "E   008 stdout log",
    "E           2  verdict product",
    "E   12 line details",
)


@pytest.mark.parametrize("raw", GUTTERED_NON_COUNTERS_INPUTS)
def test_a_guttered_line_opening_with_a_count_is_not_a_summary(raw):
    ctx = _ctx()
    emitted = K.scrub_line(raw, ctx)
    # Retention is asserted, not assumed: a redacted line would make the
    # refusal check below pass over a placeholder and prove nothing.
    assert emitted == raw, (raw, emitted)
    assert K.validate_export([emitted]) == [], (raw, emitted)


@pytest.mark.parametrize("raw", GUTTERED_NON_COUNTERS_INPUTS)
def test_the_guttered_non_counters_corpus_would_have_tripped_the_old_trigger(raw):
    """Non-vacuity: each member really does open with a count once the gutter
    is dropped, so it is a case the withdrawn trigger reached and the shipped
    one must not. A member that could never trigger would assert nothing."""
    assert K._counters_opening(K._strip_leading_gutter(raw.split())), raw
    assert not K._counters_opening(raw.split()), raw


@pytest.mark.parametrize("line", [
    # The gutter is tolerated at the LEADING position and nowhere else, so a
    # foreign token on a gutter-wrapped counters line is still refused …
    "E   1 failed, 100 passed in 45.67s -- on host alpha",
    "E   1 failed, 100 sprocketed in 45.67s",
    # … and an `E` that is not the gutter is still a token nothing vouched for.
    "1 failed, 100 passed in 45.67s E SECRET",
])
def test_the_counters_leg_still_refuses_a_foreign_token_behind_a_gutter(line):
    violations = K.validate_export([line], ROOTS)
    assert [v["reason"] for v in violations] == ["unknown-counter-word"], (
        line, violations)


@pytest.mark.parametrize("line", ["5 -foo", "5 -3", "3 + 4", "12 (a)"])
def test_the_counters_opening_trigger_needs_a_LETTER_after_the_count(line):
    """The condition the regex this helper replaced really carried.

    `_COUNTERS_OPENING_RE` required the token after the count to BEGIN with a
    letter; the helper that replaced it asked only that the token CONTAIN one,
    which fired on `5 -foo` and refused a line no counters producer emits.
    """
    assert K.validate_export([line], ROOTS) == [], line


def test_a_doubled_gutter_is_not_itself_a_violation():
    """RECORDED PLAINLY, because a leg was withdrawn to make it true.

    `E   E   SECRET PAYLOAD` is refused by nothing here, and the transformer
    emits it in no context — the assertions below drive all three. The
    doubling is not what would make such a line dangerous: this validator has
    no gutter awareness in any other leg, the single-gutter form is accepted
    too, and the payload is judged by the root, denylist and free-text legs
    identically either way. A leg refusing the doubled form would therefore
    close no disclosure class while refusing the `assert` bodies pytest
    really produces.
    """
    assert K.validate_export(["E   E   SECRET PAYLOAD"], ROOTS) == []
    assert K.validate_export(["E   SECRET PAYLOAD"], ROOTS) == []
    # The transformer, which DOES hold the vocabulary, redacts it in every
    # context — including one whose vocabulary vouches for the gutter letter
    # itself, which is the only reading under which the withdrawn leg's
    # `E   E   share diverged` row could ever have been a measurement.
    redacted = "E   " + K.UNCLASSIFIED_PLACEHOLDER
    assert K.scrub_line("E   E   SECRET PAYLOAD", _closed_ctx()) == redacted
    assert K.scrub_line("E   E   SECRET PAYLOAD", _open_ctx()) == redacted
    assert K.scrub_line(
        "E   E   SECRET PAYLOAD",
        _ctx(known_tokens=set(KNOWN_TOKENS) | {"e"}, is_public_path=lambda p: True),
    ) == redacted
    # And the row itself: `e` is not in this repository's vocabulary, so the
    # permissive context redacts the line the comment used to call verbatim.
    assert K.scrub_line("E   E   share diverged", _open_ctx()) == redacted
    assert "e" not in KNOWN_TOKENS


def _redaction_corpus(bad_lines, good_lines):
    lines = list(good_lines)
    for offset, bad in enumerate(bad_lines):
        lines.insert(min(offset * 3 + 1, len(lines)), bad)
    return lines


GOOD_EXTRACT_LINE = "[cctally-test-all] run r-1: sanitized failure extract over 3 subjects"
# A STRUCTURAL violation: the counters leg, one of the three legs whose false
# positives motivated per-line degradation.
BAD_EXTRACT_LINE = "1 failed, 100 sprocketed in 45.67s"
# A heuristic prose violation. Its own line is removed, while neighbouring
# sanitizer-vouched evidence remains publishable.
LEAKED_CONTENT_LINE = (
    "the project reported an unexpected balance for this customer today"
)


def test_a_flagged_line_is_replaced_and_the_rest_of_the_extract_survives():
    """The structural half of the nested-gutter regression.

    A validator violation used to destroy the whole export, so one false
    positive cost the operator every byte of the failure extract — the same
    class as over-redaction, at the file level.
    """
    lines = _redaction_corpus([BAD_EXTRACT_LINE], [GOOD_EXTRACT_LINE] * 20)
    violations = K.validate_export(lines, ROOTS)
    assert len(violations) == 1, violations
    out, record = K.apply_validation_redactions(lines, violations, ROOTS)
    assert record["refused"] is False, record
    assert record["redacted"] == 1 and record["total"] == len(lines), record
    assert record["reasons"] == ["unknown-counter-word"], record
    # Fail-closed for the offending line: its bytes are gone.
    assert BAD_EXTRACT_LINE not in out
    assert "sprocketed" not in "\n".join(out)
    # And the rest of the extract really did survive.
    assert out.count(GOOD_EXTRACT_LINE) == 20, out
    # Never silent: the count and the distinct reasons are stated in the file.
    assert record["notice"] and "1 of 21" in record["notice"], record
    assert "unknown-counter-word" in record["notice"], record
    # The replacement and the notice are output, so they clear the validator.
    assert K.validate_export(out + [record["notice"]], ROOTS) == []


def test_one_free_form_violation_degrades_only_its_line():
    """A heuristic prose hit cannot erase sanitizer-vouched neighbouring lines."""
    lines = [GOOD_EXTRACT_LINE] * 99 + [LEAKED_CONTENT_LINE]
    violations = K.validate_export(lines, ROOTS)
    assert [v["reason"] for v in violations] == ["free-form-text"], violations
    out, record = K.apply_validation_redactions(lines, violations, ROOTS)
    assert record["refused"] is False, record
    assert record["refusal"] is None, record
    assert LEAKED_CONTENT_LINE not in out, out
    assert out.count(GOOD_EXTRACT_LINE) == 99, out
    assert record["notice"] and "1 of 100" in record["notice"], record


def test_a_structural_violation_degrades_per_line_at_any_rate():
    """The complement, and the reason the proportional escape was withdrawn.

    A structural leg's false positive costs its own line however often it
    fires. Half the extract is refused here and the other half still
    publishes, which the previous quarter-of-the-lines threshold would have
    turned into no export file at all.
    """
    lines = [BAD_EXTRACT_LINE] * 5 + [GOOD_EXTRACT_LINE] * 5
    violations = K.validate_export(lines, ROOTS)
    assert len(violations) == 5, violations
    out, record = K.apply_validation_redactions(lines, violations, ROOTS)
    assert record["refused"] is False, record
    assert record["refusal"] is None, record
    assert BAD_EXTRACT_LINE not in out, out
    assert out.count(GOOD_EXTRACT_LINE) == 5, out
    assert record["notice"] and "5 of 10" in record["notice"], record


def test_a_denylist_content_violation_refuses_even_beside_per_line_ones():
    """The mixed case, and the reason the refusal cause is recorded.

    The denylist content violation is not first in the list, so a caller
    reporting `violations[0]["reason"]` would name the structural leg — a leg
    that did not cause the refusal and whose false positives are precisely why
    the per-line degradation exists.
    """
    leaked_email = "maintainer@example.invalid"
    lines = [BAD_EXTRACT_LINE] * 3 + [LEAKED_CONTENT_LINE, leaked_email] + [
        GOOD_EXTRACT_LINE] * 20
    violations = K.validate_export(lines, ROOTS)
    assert violations[0]["reason"] == "unknown-counter-word", violations
    _out, record = K.apply_validation_redactions(lines, violations, ROOTS)
    assert record["refused"] is True, record
    assert record["refusal"] == "email", record


# The denylist reasons deliberately filed in `PER_LINE_VIOLATION_REASONS`,
# declared here by name so that the case below stays fail-closed for every leg
# nobody declared. `token-credential` is the only member: #769 S7 filed it after
# measuring that its designed firing classes occur with the transformer working
# exactly as shipped, so its firing is not evidence the unflagged lines cannot
# be trusted. The argument, the corpus figures and the positional requirement
# the filing puts on `_FORBIDDEN` are recorded on the set itself.
DECLARED_PER_LINE_DENYLIST_REASONS = ("token-credential",)


@pytest.mark.parametrize("reason", sorted(
    {name for name, _ in K._FORBIDDEN} | {"unsubstituted-root"}))
def test_every_denylist_content_leg_is_outside_the_per_line_set(reason):
    """The classification, checked against the leg table rather than against a
    transcription of it. A leg added to `_FORBIDDEN` later is a denylist leg
    by default, which is the fail-closed direction; this pins that it stays
    one unless somebody declares it above.

    The declaration is a tuple in this file rather than a read of the kernel's
    own set, because reading the set would make the case restate the thing it
    checks and every future filing would pass silently.
    """
    if reason in DECLARED_PER_LINE_DENYLIST_REASONS:
        assert reason in K.PER_LINE_VIOLATION_REASONS, (
            "%s is declared as a per-line denylist reason here but the kernel "
            "does not file it, so the declaration is stale" % reason
        )
        return
    assert reason not in K.PER_LINE_VIOLATION_REASONS, reason

# A failing pytest log of the shape this estate really produces, used to
# measure what a PARTIAL transformer fault publishes.
PARTIAL_FAULT_LOG = (
    "============================= test session starts ==============================",
    "tests/test_share_render.py::test_share_product FAILED",
    "    def test_share_product(tmp_path):",
    ">       assert result == expected",
    "E       AssertionError: the golden did not match",
    "E       assert 'acme holdings quarterly merger summary' == 'the expected text'",
    "tests/test_share_render.py:118: AssertionError",
    "--------------------------- Captured stdout call ---------------------------",
    "the project reported an unexpected balance for this customer today",
    "FAIL share: product diverged",
    "[ 12/56] FAIL  share  product  3 failed  112s",
    "Verdict: FAIL",
    "Total: 56 harnesses",
    "1 failed, 511 passed in 45.67s (0:01:01)",
)
PARTIAL_FAULT_LEAK = (
    "E       assert 'acme holdings quarterly merger summary' == 'the expected text'"
)


def test_a_vocabulary_stage_fault_redacts_every_detected_leak(monkeypatch):
    """Quote and prose backstops fail closed per line when vocabulary breaks."""
    ctx = _open_ctx()
    monkeypatch.setattr(
        K, "unknown_vocabulary", lambda text, c, spans=(): []
    )
    out = [K.scrub_line(line, ctx) for line in PARTIAL_FAULT_LOG]
    # The single-quoted repr is independently stopped by the transformer.
    assert PARTIAL_FAULT_LEAK not in out, out
    # The unquoted sentence demonstrates that the injected vocabulary fault
    # really fired and leaves work for the independent validator.
    assert LEAKED_CONTENT_LINE in out, out
    violations = K.validate_export(out, ROOTS)
    assert [v["reason"] for v in violations] == ["free-form-text"], violations
    assert violations[0]["excerpt"] == LEAKED_CONTENT_LINE, violations
    redacted, record = K.apply_validation_redactions(out, violations, ROOTS)
    assert record["refused"] is False, record
    assert LEAKED_CONTENT_LINE not in redacted, redacted
    assert K.validate_export(redacted + [record["notice"]], ROOTS) == []


def test_an_unclassifiable_violation_refuses_rather_than_degrading():
    # A violation with no reason at all is not a structural one. It is a
    # verdict this function cannot read, and it takes the conservative branch.
    _out, record = K.apply_validation_redactions(
        [GOOD_EXTRACT_LINE] * 10, [{"index": 0}], ROOTS)
    assert record["refused"] is True, record
    assert record["refusal"] == "unclassified-violation", record


@pytest.mark.parametrize("reason", sorted(
    {name for name, _ in K._FORBIDDEN}
    | {"unsubstituted-root", "free-form-text", "unnormalized-parameter",
       "text-after-exception-placeholder", "unknown-counter-word"}
))
def test_every_redaction_placeholder_clears_the_validator(reason):
    # A reason string that did not clear the validator would publish through
    # the very gate this replacement stands in for.
    placeholder = K.VALIDATION_REDACTION_TEMPLATE % reason
    assert K.validate_export([placeholder], ROOTS) == [], placeholder
    notice = K.VALIDATION_REDACTION_NOTICE % (2, 27, reason)
    assert K.validate_export([notice], ROOTS) == [], notice


def test_a_violation_index_that_addresses_no_line_refuses_wholesale():
    # There is nothing safe to publish around a violation that cannot be
    # located, so this escalates rather than writing the extract untouched.
    # The reason is a STRUCTURAL one on purpose: a content reason would take
    # the refusal branch above and this branch would never be reached.
    lines = [GOOD_EXTRACT_LINE] * 10
    _out, record = K.apply_validation_redactions(
        lines, [{"index": 99, "reason": "unknown-counter-word"}], ROOTS)
    assert record["refused"] is True, record
    assert record["refusal"] == "unlocatable-violation", record


def test_no_violations_leaves_the_extract_and_the_record_untouched():
    lines = [GOOD_EXTRACT_LINE] * 3
    out, record = K.apply_validation_redactions(lines, [], ROOTS)
    assert out == lines
    assert record == {
        "redacted": 0, "total": 3, "reasons": [], "notice": None,
        "refused": False, "refusal": None,
    }


def test_a_single_gutter_the_transformer_really_emits_is_still_accepted():
    assert K.validate_export(
        ["E   TimeoutError: [REDACTED: exception message]",
         "E   [REDACTED: unclassified line]",
         "E       assert 2 + 2 == 5",
         # The counters shapes the corpus above drives through the
         # transformer, stated here as literals too: this test is what the
         # session's third false positive was measured against, and it passed
         # while refusing every one of them.
         "E         1 failed in 0.42s",
         "E   1 failed, 2 passed in 3.21s",
         "  E   3 passed in 1.00s",
         "E       1 failed, 100 passed in 45.67s (0:01:01)"], ROOTS) == []


# The classifiers the transformer decides with. The validator may share the
# EMITTED placeholder constants — those are output, not decisions — but not
# one of these.
TRANSFORMER_CLASSIFIERS = (
    "_PYTEST_NODE_RE", "_PYTEST_GUTTER_RE", "_PYTEST_COUNTERS_RE",
    "_PYTEST_COUNT_WORD", "_PYTEST_SHORT_FRAME_RE", "_PYTEST_ASSERTION_RE",
    "_STRUCTURED_VERBATIM", "_STRUCTURED_PREFIX", "_SECTION_RULE_RE",
    "_MARKER_PREFIX_RE", "_EXCEPTION_RE", "_TRACEBACK_RE", "_DIFF_HEADER_RE",
    "scrub_line", "_is_ordinary", "unknown_vocabulary",
    # #1109: the contextual header emission decides what the extract shows.
    "SESSION_VIOLATION_HEADERS", "_SGR_RE", "pytest_session_violation_ranges",
)


def _names_reachable_from(tree, function_name):
    """Every module-level name `function_name` reads, transitively.

    Searching the function's own source text is not enough: a leg formulated
    as a module-level constant is invisible to it, which is how
    `_COUNTERS_SHAPE_RE`, `_NODE_PARAM_SPAN_RE` and `_EXCEPTION_PLACEHOLDER_TEXT`
    escaped the previous version of this check entirely.
    """
    assignments = {}

    def _record(target, value):
        """One binding, over every module-level assignment FORM.

        Collecting `ast.Assign` with an `ast.Name` target alone left two forms
        of the very counterexample this check exists to close.
        `SHAPE: object = _PYTEST_COUNTERS_RE` is an `AnnAssign` and resolved
        to nothing but its own name; `A, B = X, Y` binds through an
        `ast.Tuple` target and did the same.
        """
        if isinstance(target, ast.Name):
            assignments[target.id] = value
            return
        if not isinstance(target, (ast.Tuple, ast.List)):
            return
        paired = (
            value.elts
            if isinstance(value, (ast.Tuple, ast.List))
            and len(value.elts) == len(target.elts)
            else None
        )
        for position, element in enumerate(target.elts):
            # An unpacking whose right-hand side is not a matching literal
            # sequence binds every name to the WHOLE value. That
            # over-approximates reachability, which is the safe direction for
            # a disjointness check: it can only report a restatement that is
            # not there, never miss one that is.
            _record(element, paired[position] if paired else value)

    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _record(target, node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            _record(node.target, node.value)
        elif isinstance(node, ast.FunctionDef):
            # A HELPER the leg calls is part of the leg. Without this, moving
            # a restatement one call deep would hide it from this check, and
            # the leg's own trigger is written as two helpers.
            assignments.setdefault(node.name, node)
    start = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == function_name
    )
    reached, seen, queue = set(), set(), [start]
    while queue:
        for sub in ast.walk(queue.pop()):
            if not isinstance(sub, ast.Name):
                continue
            reached.add(sub.id)
            if sub.id in assignments and sub.id not in seen:
                seen.add(sub.id)
                queue.append(assignments[sub.id])
    return reached


def test_the_validator_legs_are_written_independently_of_the_transformer():
    # The disjointness the mutation canaries above prove behaviourally,
    # asserted statically as well. It follows the module-level names the
    # function really references rather than searching its body text, so a leg
    # that assigned `_COUNTERS_SHAPE_RE = _PYTEST_COUNTERS_RE` is caught.
    tree = ast.parse((REPO / "bin" / "_lib_test_evidence.py").read_text())
    reached = _names_reachable_from(tree, "_structural_violation")
    # Non-vacuity: the walk must really have reached the leg constants, and
    # must have descended into the trigger's helpers — `_COUNTERS_BANNER_CHAR`
    # is referenced from `_counters_opening` and from nowhere else.
    assert "_COUNTERS_ALLOWED_WORDS" in reached, sorted(reached)
    assert "_NODE_TOKEN_RE" in reached, sorted(reached)
    assert "_COUNTERS_BANNER_CHAR" in reached, sorted(reached)
    shared = sorted(reached.intersection(TRANSFORMER_CLASSIFIERS))
    assert not shared, shared


@pytest.mark.parametrize("binding", [
    # The counterexample the first version of the check would have passed:
    # a leg constant assigned straight from the transformer's own classifier.
    "_COUNTERS_SHAPE_RE = _PYTEST_COUNTERS_RE",
    # The same restatement in an ANNOTATED assignment. The walk collected
    # `ast.Assign` only, so this resolved to its own name and stopped there.
    "_COUNTERS_SHAPE_RE: object = _PYTEST_COUNTERS_RE",
    # And through tuple unpacking, element-wise…
    "_COUNTERS_SHAPE_RE, _OTHER = _PYTEST_COUNTERS_RE, None",
    # …and where the right-hand side is not a matching literal sequence, so
    # every bound name reaches the whole value.
    "_COUNTERS_SHAPE_RE, _OTHER = (_PYTEST_COUNTERS_RE, None, None)[:2]",
])
def test_the_static_disjointness_check_sees_a_module_level_restatement(binding):
    tree = ast.parse(
        "import re\n"
        "_PYTEST_COUNTERS_RE = re.compile('x')\n"
        + binding + "\n"
        "def _structural_violation(text):\n"
        "    return _COUNTERS_SHAPE_RE.match(text)\n"
    )
    reached = _names_reachable_from(tree, "_structural_violation")
    assert "_PYTEST_COUNTERS_RE" in reached, sorted(reached)


def test_the_static_disjointness_check_follows_a_helper_the_leg_calls():
    # A restatement moved one call deep. The walk collected module-level
    # ASSIGNMENTS only, so a helper's body was never entered and the leg's own
    # trigger — which is written as two helpers — was checked at its call site
    # and nowhere else.
    tree = ast.parse(
        "import re\n"
        "_PYTEST_COUNTERS_RE = re.compile('x')\n"
        "def _trigger(text):\n"
        "    return _PYTEST_COUNTERS_RE.match(text)\n"
        "def _structural_violation(text):\n"
        "    return _trigger(text)\n"
    )
    reached = _names_reachable_from(tree, "_structural_violation")
    assert "_PYTEST_COUNTERS_RE" in reached, sorted(reached)


@pytest.mark.parametrize("name,raw", sorted(CANARIES.items()))
def test_the_validator_rejects_every_raw_canary(name, raw):
    violations = K.validate_export([raw], ROOTS)
    assert violations, f"{name} passed the validator unscrubbed"


def test_the_validator_accepts_a_correctly_scrubbed_export():
    lines = K.build_scrubbed_extract(
        {"share": ["FAIL: a", CANARIES["prose_1"], CANARIES["email_1"]]},
        _ctx(),
        {"share": 4},
    )
    assert K.validate_export(lines, ROOTS) == []


def test_the_validator_accepts_the_generated_forms_the_transformer_emits():
    # A validator that rejects lines the transformer legitimately produces
    # would refuse every export, so the two must agree on real output.
    emitted = [
        K.scrub_line(line, _ctx())
        for line in [
            "[ 12/56] FAIL  share             product      3 failed   112s",
            "[cctally-test-all] shell pool complete",
            "Timing: total=1054s  shell-pool=548s  pytest=506s",
            "Verdict: product",
            "passed: 340   failed: 0",
            "case-floor-unmet",
            "Traceback (most recent call last):",
            '  File "/repo/bin/cctally-test-all", line 42, in main',
            "ValueError: user maintainer@example.invalid is unknown",
            "FAIL: dedup /Users/testuser/.claude/projects/x/a.jsonl",
            "@@ -1,4 +1,4 @@",
            "---- cctally-diff-test FAIL details ----",
        ]
    ]
    assert K.validate_export(emitted, ROOTS) == []


@pytest.mark.parametrize("name,raw", sorted(CANARIES.items()))
def test_a_transformer_that_admits_a_canary_is_caught_by_the_validator(name, raw):
    # Force the transformer's unsafe branch to return the raw line, as a
    # classifier bug would. The independently written validator must still
    # catch it, or the second check proves nothing.
    original = K.scrub_line
    try:
        K.scrub_line = lambda line, ctx: line          # type: ignore[assignment]
        lines = K.build_scrubbed_extract({"s": [raw]}, _ctx(), {"s": 2})
        # Non-vacuity: the mutation really fired and the raw line is present.
        assert raw in lines, lines
        assert K.validate_export(lines, ROOTS), f"{name} passed the validator"
    finally:
        K.scrub_line = original                        # type: ignore[assignment]


@pytest.mark.parametrize("path", [
    "/root/secret/x",
    "/Volumes/EXTERNAL/repos/cctally-dev/x",
    "/Library/Keychains/login.keychain-db",
    "/etc/passwd",
    "/mnt/data/exports/q3",
    "/srv/backups/stats.db",
])
def test_the_validator_rejects_any_absolute_path_not_only_known_roots(path):
    # Enumerating known-bad roots misses the rest of the filesystem, and this
    # maintainer's checkout physically lives under one of the misses.
    assert K.validate_export([f"read {path} ok"], ROOTS), path


def test_the_validator_still_admits_relative_and_placeholder_paths():
    # The inverted rule must not reject what the transformer legitimately
    # emits, or every export would be refused and the detector becomes an
    # outage.
    assert K.validate_export([
        "bin/cctally-test-all:373: boom",
        "python3 bin/cctally-mirror-public --public-clone ../public --reconcile --yes",
        '  File "bin/cctally-test-all", line 42, in main',
        "FAIL: dedup <home><path>",
        "--- <path>",
        "[ 38/56] PASS  diff  340 cases  48s",
        "[TRUNCATED: 4 lines omitted; full log retained at logs/share.log]",
    ], ROOTS) == []


def test_the_validator_catches_single_quoted_prose_inside_an_assertion():
    line = "E       assert 'acme holdings quarterly merger summary' == expected"
    violations = K.validate_export([line], ROOTS)
    assert [v["reason"] for v in violations] == ["free-form-text"], violations


# Each entry is rejected by exactly one leg of the transformer's ordinariness
# test. Disabling that leg makes the transformer return the line unchanged,
# which is what a classifier bug does, and the independently written validator
# must then be the thing that catches it.
LEG_CORPUS = (
    ("safe_line", "status ok\x07 continue"),
    # No space before the run: a word boundary there would let the typed
    # `<b64>` substitution fire first, and the opaque-run leg would never be
    # reached, so the entry would test a different leg than the one it names.
    ("opaque_run", "trace_" + "q" * 44),
    ("json_key", 'seen {"cwd":1} here'),
    ("quoted_free_text", '"we do not know"'),
    ("vocabulary", "the client hated the quarterly revenue numbers"),
)


def _leg_ctx(leg, raw):
    """A context that isolates the leg under test.

    Every entry except the vocabulary one is given a vocabulary that vouches
    for its words, because otherwise the vocabulary leg would reject all five
    and no other leg's removal would be observable — the corpus would pass
    while proving nothing about the leg it names.
    """
    if leg == "vocabulary":
        return _ctx()
    return _ctx(known_tokens=set(re.findall(r"[A-Za-z]+", raw)))


def _disable_leg(monkeypatch, leg):
    always = re.compile(r"")
    never = re.compile(r"(?!x)x")
    if leg == "safe_line":
        monkeypatch.setattr(K, "_SAFE_LINE_RE", always)
    elif leg == "opaque_run":
        monkeypatch.setattr(K, "_OPAQUE_RUN_RE", never)
    elif leg == "json_key":
        monkeypatch.setattr(K, "_JSON_KEY_RE", never)
    elif leg == "quoted_free_text":
        monkeypatch.setattr(K, "_has_quoted_free_text", lambda text: False)
    elif leg == "vocabulary":
        monkeypatch.setattr(
            K, "unknown_vocabulary", lambda text, ctx, path_spans=(): []
        )
    else:                                              # pragma: no cover
        raise AssertionError(f"unknown leg {leg!r}")


@pytest.mark.parametrize("leg,raw", LEG_CORPUS)
def test_every_leg_corpus_entry_is_redacted_with_every_leg_in_place(leg, raw):
    # The premise of the mutation test below: with every leg in place the line
    # is redacted, and with only THIS leg disabled it is not.
    assert K.scrub_line(raw, _leg_ctx(leg, raw)) == K.UNCLASSIFIED_PLACEHOLDER, raw


@pytest.mark.parametrize("leg,raw", LEG_CORPUS)
def test_a_mutated_classifier_leg_is_caught_by_the_independent_validator(
    leg, raw, monkeypatch
):
    _disable_leg(monkeypatch, leg)
    out = K.scrub_line(raw, _leg_ctx(leg, raw))
    # Non-vacuity: the mutation really fired, so the transformer admitted
    # content it must not have.
    assert out != K.UNCLASSIFIED_PLACEHOLDER, (leg, out)
    assert K.validate_export([out], ROOTS), (leg, out)


def test_the_validator_rejects_a_structurally_unknown_form():
    # Not a placeholder, not a generated line, not a recognised shape.
    assert K.validate_export(["\x00\x01 binary garbage \x02"], ROOTS)


def test_the_validator_reports_index_reason_and_excerpt():
    violations = K.validate_export(["ok", CANARIES["email_1"]], ROOTS)
    assert len(violations) == 1
    assert violations[0]["index"] == 1
    assert violations[0]["reason"] == "email"
    assert CANARIES["email_1"] in violations[0]["excerpt"]


def test_the_validator_rejects_an_unsubstituted_root_even_without_a_secret():
    assert K.validate_export(["/repo/bin/x"], ROOTS)


# ------------------------------------------------------------------ retention


def _run(rid, state="completed", outcome="pass", started=0, size=1000,
         pid=None, pid_start=None):
    return {
        "run_id": rid, "remote_dir": "cctally-dev", "state": state,
        "outcome": outcome, "started_epoch": started, "finished_epoch": started + 60,
        "bytes": size, "pid": pid, "pid_start": pid_start,
    }


def test_an_active_run_whose_process_is_gone_becomes_abandoned():
    runs = [_run("r1", state="active", pid=999, pid_start="Sat Aug  9 14:04:07 2026")]
    out = K.reconcile_run_states(runs, live_pids={})
    assert out[0]["state"] == "abandoned"


def test_an_active_run_whose_process_matches_stays_active():
    runs = [_run("r1", state="active", pid=999, pid_start="Sat Aug  9 14:04:07 2026")]
    out = K.reconcile_run_states(runs, live_pids={999: "Sat Aug  9 14:04:07 2026"})
    assert out[0]["state"] == "active"


def test_an_active_run_with_no_recorded_start_identity_becomes_abandoned():
    # `live_pids.get(999)` and a missing `pid_start` are both None, so an
    # equality test read the run as live and protected it from eviction for
    # good. An identity that cannot be corroborated is gone, not alive.
    runs = [_run("r1", state="active", pid=999, pid_start=None)]
    out = K.reconcile_run_states(runs, live_pids={})
    assert out[0]["state"] == "abandoned"


def test_reconcile_run_states_refuses_a_state_outside_the_registry():
    runs = [_run("r1", state="running")]
    with pytest.raises(ValueError) as exc:
        K.reconcile_run_states(runs, live_pids={})
    assert "running" in str(exc.value)
    for state in K.RUN_STATES:
        K.reconcile_run_states([_run("r1", state=state)], live_pids={})


def test_an_active_run_whose_pid_was_reused_becomes_abandoned():
    # A recycled pid with a different process-start identity is a different
    # process, so the run it claims to own is gone.
    runs = [_run("r1", state="active", pid=999, pid_start="Sat Aug  9 14:04:07 2026")]
    out = K.reconcile_run_states(runs, live_pids={999: "Sun Aug 10 09:00:00 2026"})
    assert out[0]["state"] == "abandoned"


def test_reconcile_run_states_does_not_mutate_its_input():
    runs = [_run("r1", state="active", pid=999, pid_start="X")]
    K.reconcile_run_states(runs, live_pids={})
    assert runs[0]["state"] == "active"


def test_age_eviction_removes_runs_past_the_window():
    day = 86400
    runs = [_run("old", started=0), _run("new", started=10 * day)]
    plan = K.plan_evidence_evictions(runs, live_pids={}, now_epoch=10 * day, max_age_days=7)
    assert [r["run_id"] for r in plan["evict"]] == ["old"]


def test_cap_eviction_takes_passing_runs_before_failing_ones():
    runs = [
        _run("p1", outcome="pass", started=1, size=600),
        _run("f1", outcome="fail", started=2, size=600),
        _run("p2", outcome="pass", started=3, size=600),
    ]
    plan = K.plan_evidence_evictions(runs, live_pids={}, now_epoch=100, max_bytes=1300)
    evicted = [r["run_id"] for r in plan["evict"]]
    assert evicted[0] == "p1"
    assert "f1" not in evicted or evicted.index("f1") > evicted.index("p2")


def test_a_failing_run_is_evicted_only_after_every_passing_one():
    runs = [
        _run("p1", outcome="pass", started=1, size=600),
        _run("f1", outcome="fail", started=2, size=600),
        _run("p2", outcome="pass", started=3, size=600),
    ]
    plan = K.plan_evidence_evictions(runs, live_pids={}, now_epoch=100, max_bytes=500)
    evicted = [r["run_id"] for r in plan["evict"]]
    assert evicted == ["p1", "p2", "f1"], evicted


def test_a_live_active_run_and_the_current_run_are_never_evicted():
    runs = [
        _run("live", state="active", pid=4821, pid_start="X", size=10**9),
        _run("cur", size=10**9),
    ]
    plan = K.plan_evidence_evictions(
        runs, live_pids={4821: "X"}, now_epoch=100, max_bytes=1000,
        protect_ids=("cur",),
    )
    assert plan["evict"] == []
    assert plan["over_cap"] is True


def test_eviction_reconciles_stale_active_runs_before_it_applies_the_cap():
    # Spec section 2 fixes the order: age, then reconcile active to
    # abandoned, then cap. A caller that reconciled afterwards left a
    # dead-but-active run protected from eviction for good and the cap
    # unenforceable, so the ordering is inside the function rather than a
    # rule the caller has to remember.
    runs = [
        _run("dead", state="active", pid=999, pid_start="X", started=1, size=10**9),
        _run("cur", started=2, size=10),
    ]
    plan = K.plan_evidence_evictions(
        runs, live_pids={}, now_epoch=100, max_bytes=1000, protect_ids=("cur",)
    )
    assert [r["run_id"] for r in plan["evict"]] == ["dead"]
    assert plan["over_cap"] is False
    assert [r["state"] for r in plan["keep"]] == ["completed"]


def test_plan_evidence_evictions_will_not_run_without_the_live_process_map():
    # Reconciliation cannot be skipped by forgetting an argument.
    with pytest.raises(TypeError):
        K.plan_evidence_evictions([_run("r1")], now_epoch=100)


def test_eviction_records_gaps_rather_than_a_single_boundary():
    day = 86400
    runs = [_run("a", started=1 * day), _run("b", started=2 * day),
            _run("c", started=3 * day)]
    plan = K.plan_evidence_evictions(runs, live_pids={}, now_epoch=4 * day, max_bytes=1500)
    assert plan["gaps"], "evicting a middle run must be reported as a gap"


def test_a_hole_is_reported_with_its_full_extent_not_its_last_record():
    # Two adjacent evictions are one hole, and the hole starts at the first
    # record lost, not the last. A denominator computed from the wrong
    # boundary overstates coverage.
    day = 86400
    runs = [
        _run("a", outcome="fail", started=1 * day, size=100),
        _run("b", outcome="pass", started=2 * day, size=100),
        _run("c", outcome="pass", started=3 * day, size=100),
        _run("d", outcome="fail", started=4 * day, size=100),
    ]
    plan = K.plan_evidence_evictions(runs, live_pids={}, now_epoch=5 * day, max_bytes=250)
    assert sorted(r["run_id"] for r in plan["evict"]) == ["b", "c"]
    assert len(plan["gaps"]) == 1, plan["gaps"]
    assert plan["gaps"][0]["from_epoch"] == 2 * day
    assert plan["gaps"][0]["to_epoch"] == 4 * day


def test_coverage_is_complete_when_nothing_was_evicted():
    runs = [_run("a", started=1), _run("b", started=2)]
    plan = K.plan_evidence_evictions(runs, live_pids={}, now_epoch=100, max_bytes=10**9)
    assert plan["evict"] == []
    assert plan["gaps"] == []
    assert plan["coverage"] == "complete"


def test_coverage_is_degraded_once_a_gap_exists():
    day = 86400
    runs = [_run("a", started=1 * day, size=1000), _run("b", started=2 * day, size=1000)]
    plan = K.plan_evidence_evictions(runs, live_pids={}, now_epoch=3 * day, max_bytes=1000)
    assert plan["coverage"] == "degraded"


def test_render_retention_notice_states_counts_bytes_and_classes():
    plan = {
        "evict": [_run("p1", outcome="pass", size=600)],
        "keep": [], "over_cap": False, "gaps": [], "bytes_after": 0,
    }
    text = K.render_retention_notice(plan)
    assert "EVIDENCE EVICTED" in text
    assert "1" in text and "600" in text and "pass" in text


def test_render_retention_notice_is_empty_when_nothing_was_evicted():
    plan = {"evict": [], "keep": [], "over_cap": False, "gaps": [], "bytes_after": 0}
    assert K.render_retention_notice(plan) == ""


def test_render_retention_notice_names_the_reason_and_the_over_cap_state():
    day = 86400
    runs = [_run("old", started=0, size=10), _run("cur", started=10 * day, size=10**9)]
    plan = K.plan_evidence_evictions(
        runs, live_pids={}, now_epoch=10 * day, max_bytes=1000, protect_ids=("cur",)
    )
    text = K.render_retention_notice(plan)
    assert "age" in text
    assert "over cap" in text


# --------------------------------------------------------- the mirror boundary


def _kernel_source():
    return (REPO / "bin" / "_lib_test_evidence.py").read_text()


# The tripwires that forbid the maintainer's real identity and this estate's
# private vocabulary live in `tests/test_private_disclosure_guards.py`, which
# `.mirror-allowlist` keeps private. A tripwire must hardcode the
# literal it forbids, so a tripwire in a PUBLISHED file publishes exactly what
# it exists to keep unpublished; a tripwire does not have to live in the file it
# scans, and the private one scans the whole public tree rather than two named
# files. Nothing identity-shaped may be added back here.


def test_the_public_kernel_imports_only_the_standard_library():
    # The published tree carries this module and no dependency of it beyond
    # the standard library, so an import of anything else breaks the mirror.
    tree = ast.parse(_kernel_source())
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    # Enumerated rather than probed, so a NEW name has to be justified here
    # before it can ship. `gzip`, `json` and `os` were added by #630 S1 F3's
    # `merge_duration_legs`, which is the module's one I/O function. `zlib` is
    # the same function's error vocabulary: a leg file left by a killed process
    # is a truncated gzip member, and the decompressor raises `zlib.error` for
    # one whose bytes no longer decode. Both are built-in C modules of the
    # standard library, and `gzip` imports `zlib` itself, so neither adds a
    # dependency the published tree does not already carry. #940 (contract C8)
    # adds `datetime` for the seeded-loss retention horizon, and `hashlib`
    # serves the forbidden-vocabulary digests; both are standard-library
    # modules on both Darwin and the Ubuntu lane. The test
    # regime reset (session 4) adds two with the disclosure facts it moved here
    # from the retired private observability kernel: `subprocess` (the one
    # `git ls-files` the known tokens and public paths are read from) and
    # `importlib` (loading the mirror's own matcher, `.githooks/_match.py`).
    assert modules <= {"__future__", "datetime", "gzip", "hashlib", "importlib",
                       "json", "os", "re", "subprocess", "zlib"}, modules


# ------------------------------------------------ per-test durations merge (#630 S1)


def _leg_file(tmp_path, leg, finished=True, records=2, name=None,
              exit_status=0, omit_exit_status=False):
    """One leg's intermediate file, in exactly the shape the pytest plugin
    writes: gzip JSONL, one record per phase, terminated by a footer only when
    the session reached `pytest_sessionfinish`.

    `finished=False` writes a CLEANLY CLOSED file with the footer omitted.
    That is a synthetic state — the plugin either writes a footer and closes,
    or is killed and leaves a truncated stream — so it exercises the
    missing-footer branch and nothing about truncation.
    `_truncated_leg_file` below covers what the producer really leaves.
    """
    path = tmp_path / (name or f"durations-{leg}.jsonl.gz")
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as handle:
        for idx in range(records):
            handle.write(json.dumps({
                "nodeId": f"tests/x.py::test_{idx}",
                "phase": "call",
                "durationSeconds": 0.125,
                "outcome": "passed",
                "leg": leg,
            }) + "\n")
        if finished:
            footer = {
                "footer": True,
                "leg": leg,
                "records": records,
                "sessionFinished": True,
            }
            if not omit_exit_status:
                footer["exitStatus"] = exit_status
            handle.write(json.dumps(footer) + "\n")
    return str(path)


def _truncated_leg_file(tmp_path, leg, keep=0.6, records=400):
    """What a KILLED process really leaves: a gzip member cut mid-stream.

    Enough records that the surviving prefix still decodes into some of them,
    because a fixture whose prefix decodes to nothing cannot show that the
    merge keeps what it could read.
    """
    path = pathlib.Path(_leg_file(tmp_path, leg, records=records))
    raw = path.read_bytes()
    path.write_bytes(raw[: int(len(raw) * keep)])
    return str(path)


def _read_merged(path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def test_merge_marks_an_unfinished_leg_incomplete(tmp_path):
    # A leg whose process died before pytest_sessionfinish has no footer.
    # Publishing it as complete would let a consumer read a truncated run
    # as a run in which those tests were simply fast.
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest", finished=False)], str(out))
    assert result["complete"] is False


def test_merge_survives_a_truncated_leg_and_publishes_it_incomplete(tmp_path):
    # The one failure mode this completeness contract exists for. A member cut
    # mid-stream raises `EOFError`, which is NOT an `OSError`, so the merge
    # used to die with a traceback and publish no artifact at all — strictly
    # worse than publishing one marked incomplete.
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_truncated_leg_file(tmp_path, "pytest")], str(out))
    assert result["complete"] is False, result
    assert out.exists(), sorted(p.name for p in tmp_path.iterdir())
    footers = [r for r in _read_merged(out) if r.get("footer")]
    assert footers[0]["complete"] is False, footers


def test_merge_keeps_the_records_a_truncated_leg_did_decode(tmp_path):
    # Non-vacuity for the test above, and the point of absorbing the error
    # rather than reporting the leg absent: a partial record of a run that
    # died is what this session exists to preserve.
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_truncated_leg_file(tmp_path, "pytest", records=400)], str(out))
    assert 0 < result["records"] < 400, result["records"]
    assert result["legs"][0]["present"] is True, result["legs"]


@pytest.mark.parametrize("status", [2, 3, 4])
def test_merge_marks_a_leg_whose_session_did_not_finish_its_work(tmp_path, status):
    # 2 interrupted, 3 INTERNALERROR, 4 usage error. `pytest_sessionfinish`
    # runs on all three — `wrap_session` calls it from its `finally` block
    # whenever `initstate >= 2` — so the footer is written and says the
    # session finished. It did; it just did not run what it collected.
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest", exit_status=status)], str(out))
    assert result["complete"] is False, result
    leg = result["legs"][0]
    assert leg["sessionFinished"] is True, leg
    assert leg["exitStatus"] == status, leg
    assert leg["populationWhole"] is False, leg


@pytest.mark.parametrize("status", [0, 1, 5])
def test_an_ordinary_run_is_complete_whatever_its_verdict(tmp_path, status):
    # Exit 1 is "tests failed", which is a NORMAL, complete run and the one
    # this artifact is most often read for. 5 is "nothing collected".
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest", exit_status=status)], str(out))
    assert result["complete"] is True, result


def test_a_footer_predating_the_exit_status_is_taken_at_its_word(tmp_path):
    # Before the field existed the footer's presence WAS the signal, and
    # refusing those artifacts would rewrite history as incomplete.
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest", omit_exit_status=True)], str(out))
    assert result["complete"] is True, result


def test_merge_marks_two_finished_legs_complete(tmp_path):
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest", finished=True),
         _leg_file(tmp_path, "benchmark", finished=True)], str(out))
    assert result["complete"] is True


def test_merge_publishes_atomically(tmp_path):
    # No partially written artifact may ever be visible at the final path.
    out = tmp_path / "merged.jsonl.gz"
    K.merge_duration_legs([_leg_file(tmp_path, "pytest", finished=True)], str(out))
    assert out.exists()
    assert not list(tmp_path.glob("merged.jsonl.gz.tmp*"))


def test_merge_records_the_incomplete_state_in_the_artifact_itself(tmp_path):
    # The caller's return value is not enough: S6 and S7 read the ARTIFACT,
    # and a truncated file that carries no such statement reads as a complete
    # one in which the missing tests were simply fast.
    out = tmp_path / "merged.jsonl.gz"
    K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest", finished=False)], str(out))
    footers = [r for r in _read_merged(out) if r.get("footer")]
    assert len(footers) == 1, footers
    assert footers[0]["complete"] is False, footers


def test_merge_orders_records_by_leg_then_node_then_phase(tmp_path):
    out = tmp_path / "merged.jsonl.gz"
    K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest"), _leg_file(tmp_path, "benchmark")],
        str(out),
    )
    records = [r for r in _read_merged(out) if "nodeId" in r]
    keys = [(r["leg"], r["nodeId"], r["phase"]) for r in records]
    assert keys == sorted(keys), keys
    assert {r["leg"] for r in records} == {"pytest", "benchmark"}


def test_merge_counts_every_record_it_published(tmp_path):
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest", records=3),
         _leg_file(tmp_path, "benchmark", records=2)],
        str(out),
    )
    assert result["records"] == 5
    assert len([r for r in _read_merged(out) if "nodeId" in r]) == 5


def test_merge_treats_a_leg_file_that_never_appeared_as_incomplete(tmp_path):
    # The leg RAN — the caller only hands in legs that ran — so a missing file
    # means the process died before it could open one.
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs(
        [_leg_file(tmp_path, "pytest"), str(tmp_path / "absent.jsonl.gz")],
        str(out),
    )
    assert result["complete"] is False
    legs = {leg["leg"]: leg for leg in result["legs"]}
    assert legs["absent.jsonl.gz"]["present"] is False, result["legs"]


def test_merge_of_one_leg_is_complete_when_that_leg_finished(tmp_path):
    # The benchmark leg only runs when a serial target exists, so a single-leg
    # merge is the ordinary case and must not read as a truncated run.
    out = tmp_path / "merged.jsonl.gz"
    result = K.merge_duration_legs([_leg_file(tmp_path, "pytest")], str(out))
    assert result["complete"] is True
    assert [leg["leg"] for leg in result["legs"]] == ["pytest"]


# ------------------------------------------- the retention budget (#630 S1, F5)
#
# Every constant below is a MEASUREMENT, and each one names where it came from.
# The spec's 10 MiB per-run estimate for the durations artifact was an
# estimate, not a bound; these replace it.

# One authoritative full-suite run, tested head 8608d3167, TZ=Etc/UTC,
# verdict PASS. 40,426 records across both pytest legs.
MEASURED_DURATIONS_COMPRESSED_BYTES = 531_404
# The same records as uncompressed JSONL. Retention sums real `st_size`, so the
# compressed figure is what the cap actually meets — but a compression ratio is
# not a correctness guarantee, so the cap must still hold at this figure.
MEASURED_DURATIONS_UNCOMPRESSED_BYTES = 7_902_147
# Read from the run ledger over its own 11.06-day window, per runner.
CANONICAL_RUNS_IN_WINDOW = (152, 116)
# Bytes retained today under the seven-day horizon, per runner.
RETAINED_BASELINE_BYTES = (67_500_000, 70_300_000)


def _projected_working_set_bytes(per_run_bytes=MEASURED_DURATIONS_COMPRESSED_BYTES):
    """The worst host's projected footprint at the new horizon.

    Today's footprint scaled by 12/7 — the horizon is what the baseline was
    measured under — plus one durations artifact per canonical run the horizon
    now holds.
    """
    return max(
        int(baseline * 12 / 7) + runs * per_run_bytes
        for baseline, runs in zip(RETAINED_BASELINE_BYTES, CANONICAL_RUNS_IN_WINDOW)
    )


def test_age_horizon_covers_the_ledger_window():
    # 11.06 measured days; the cutoff is whole days * 86400, so 11 does not
    # cover it.
    assert K.DEFAULT_MAX_AGE_DAYS >= 12


def test_byte_cap_exceeds_the_projected_working_set():
    projected = _projected_working_set_bytes()
    assert K.DEFAULT_MAX_BYTES > projected, (K.DEFAULT_MAX_BYTES, projected)


def test_byte_cap_still_holds_if_the_durations_artifact_never_compressed():
    # The one place the cap could be set too low by trusting a ratio. This is
    # also what rules out keeping the previous 1 GiB cap: the uncompressed
    # worst case exceeds it.
    projected = _projected_working_set_bytes(
        MEASURED_DURATIONS_UNCOMPRESSED_BYTES)
    assert K.DEFAULT_MAX_BYTES > projected, (K.DEFAULT_MAX_BYTES, projected)
    assert projected > 1073741824, projected


def test_the_cap_stays_within_twice_the_uncompressed_worst_case():
    # A LOOSE upper bound on the safety valve, not a tightness claim. The name
    # this test used to carry ("not raised further than the measurement
    # justifies") over-claimed: the plugin always writes gzip level 6, so the
    # uncompressed case cannot occur, and against the real expected steady
    # state of about 187 MiB the 2 GiB cap has roughly eleven times the
    # headroom. What is actually asserted is that the cap did not float free
    # of the measurement altogether — it is still anchored to the largest
    # figure the measurement produced.
    projected = _projected_working_set_bytes(
        MEASURED_DURATIONS_UNCOMPRESSED_BYTES)
    assert K.DEFAULT_MAX_BYTES <= projected * 2, (K.DEFAULT_MAX_BYTES, projected)


# ------------------------------------------------- #812: the token credential

ORDINARY_TOKEN_LINES = (
    "log missing expected token for the-harness: the-needle",
    "checking token count for the run",
    "unexpected token ')' at line 4",
)


# The ordinary words each control line needs before the ordinary-word check
# will let it reach the export boundary at all. Registered in THIS CASE'S
# CONTEXT ONLY, never in the kernel's vocabulary: `KNOWN_TOKENS` above is a
# deliberately small stand-in, and the production vocabulary
# `build_known_tokens` assembles already vouches for `token`, `unexpected`,
# `at`, `count` and `run`, which is why the production-vocabulary case for #812
# lives in `tests/test_private_disclosure_guards.py` instead.
_ORDINARY_TOKEN_VOCABULARY = frozenset({
    "unexpected", "at", "token", "expected", "for", "the", "needle",
    "checking", "count", "run",
})


@pytest.mark.parametrize("line", ORDINARY_TOKEN_LINES)
def test_ordinary_token_wording_is_not_decided_as_a_credential(line):
    """#812. The ordinary English word `token` is not a credential.

    Asserted at BOTH seams, because each one alone is insufficient.

    `K._reduce` is the typed-substitution seam, and it is where the three lines
    differ decisively: the combined alternation replaced the word following
    `token` with `<credential>`, and the split pattern leaves each line byte for
    byte. Equality against the input is what makes this case fail against the
    reverted kernel.

    `K.scrub_line` is the export boundary — what the estate actually publishes —
    and a whole-line assertion there needs the surrounding ordinary words
    registered in the context. Without them the ordinary-word check refuses all
    three lines for unrelated vocabulary reasons and every one of them produces
    `[REDACTED: unclassified line]` under either credential pattern. An earlier
    form of this case asserted only `"<credential>" not in scrub_line(...)`
    against the bare stand-in vocabulary, which held against the unmodified
    kernel and therefore certified nothing.
    """
    reduced, _spans = K._reduce(line, _ctx())
    assert reduced == line, reduced
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _ORDINARY_TOKEN_VOCABULARY)
    assert K.scrub_line(line, ctx) == line


def test_the_one_ordinary_control_whose_export_changes_now_publishes():
    """#812. The only control whose exported bytes change, so the only one
    that can carry a whole-line assertion.

    The extra words come from `_ORDINARY_TOKEN_VOCABULARY` above and are
    supplied to THIS CONTEXT ONLY, not to the kernel's vocabulary.
    `KNOWN_TOKENS` above is a deliberately small stand-in for what the private
    caller assembles, and it registers neither `unexpected` nor `at` nor
    `token`, so without them the ordinary-word check refuses this line
    whichever credential pattern is in force and the case would assert nothing
    about the credential rule. Measured on the runner with the words
    registered: the old combined alternation published
    `unexpected <credential> at line 4` and the split pattern publishes the
    line unchanged, which is the transition the spec's table records.
    """
    line = "unexpected token ')' at line 4"
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _ORDINARY_TOKEN_VOCABULARY)
    assert K.scrub_line(line, ctx) == line


SEPARATED_TOKEN_CREDENTIALS = (
    "token=sk-abc123XYZdeadbeef",
    "token: ghp_9fA2kLmZq0w1e2r3t4y5u6i7o8p9",
    "token = sk-abc123XYZdeadbeef",
    "TOKEN=sk-abc123XYZdeadbeef",
)


@pytest.mark.parametrize("line", SEPARATED_TOKEN_CREDENTIALS)
def test_a_token_with_a_real_separator_is_still_redacted(line):
    """#812. Narrowing must not weaken real credential detection."""
    assert "sk-abc123XYZdeadbeef" not in K.scrub_line(line, _ctx())
    assert "ghp_9fA2kLmZq0w1e2r3t4y5u6i7o8p9" not in K.scrub_line(line, _ctx())


UNCHANGED_CREDENTIAL_WORDS = (
    "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc",
    "api_key=abc123deadbeef",
    "api-key abc123deadbeef",
    "bearer abc123deadbeef",
)


@pytest.mark.parametrize("line", UNCHANGED_CREDENTIAL_WORDS)
def test_the_other_three_credential_words_keep_the_optional_separator(line):
    """#812. Only `token` is narrowed. `bearer`, `api_key` and
    `authorization` are rarely ordinary English here, so they keep matching
    with no separator at all.

    Asserted at the typed-substitution seam, because whether the reduced line
    then publishes depends on the ordinary-word check rather than on the
    credential rule: `Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc` leaves
    the JWT body as its remainder, nothing vouches for that word, and the line
    is refused wholesale — which the spec's measurement table records as the
    behaviour before this change too. What this case pins is that the three
    words still decide a `<credential>` span with no separator present.
    """
    reduced, spans = K._reduce(line, _ctx())
    assert "<credential>" in reduced
    assert spans, "no span was decided, so nothing was classified"


ACCEPTED_TOKEN_RESIDUALS = (
    "token status",
    "token count",
    "token=",
    "token:",
)

# Registered in the residual cases' CONTEXT ONLY, for the reason given on
# `test_the_one_ordinary_control_whose_export_changes_now_publishes`: the
# stand-in `KNOWN_TOKENS` vouches for none of these words, so the ordinary-word
# check would refuse every residual line under either credential pattern and
# the cases could not distinguish them.
_RESIDUAL_VOCABULARY = frozenset({"token", "status", "count"})


@pytest.mark.parametrize("line", ACCEPTED_TOKEN_RESIDUALS)
def test_the_accepted_residual_forms_are_published_deliberately(line):
    """#812 accepted residual. Requiring a real separator plus a value newly
    admits every former `token` match lacking one. Each of these carries no
    secret, and the maintainer accepted the class explicitly. This case exists
    so that narrowing the pattern further is a deliberate decision rather than
    an accident."""
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _RESIDUAL_VOCABULARY)
    assert K.scrub_line(line, ctx) == line


def test_the_token_credential_pattern_is_anchored_on_a_real_separator():
    """#812. The existing anchoring coverage addresses `_STRUCTURED_VERBATIM`,
    not this alternation, so the alternation is pinned here."""
    patterns = [p.pattern for p, _repl in K._TYPED_PATTERNS]
    assert TRANSFORMER_TOKEN_ENTRY_PATTERN in patterns
    assert (
        r"(?i)\b(?:bearer|api[_-]?key|authorization)\b\s*[:=]?\s*\S+" in patterns
    )
    # The combined alternation that caused #812 must be gone. `bearer` appears
    # in BOTH entries now — as a bare word in the optional-separator one and as
    # the prefix of `bearer_token` in this one (#820) — so the check stays on
    # the exact adjacency that caused the outage rather than on the word.
    for pattern in patterns:
        assert "bearer|token" not in pattern


def test_the_validator_refuses_a_separated_token_credential():
    """#812. The validator is the independent backstop, so it must refuse a
    separated token credential on its own terms."""
    violations = K.validate_export(["token: ghp_9fA2kLmZq0w1e2r3t4y5u6i7o8p9"])
    assert violations, "the validator admitted a separated token credential"


def test_the_validator_admits_the_accepted_token_residuals():
    """#812. The validator must not be broader than the transformer, or it
    would refuse exports the transformer legitimately published."""
    for line in ACCEPTED_TOKEN_RESIDUALS:
        assert not K.validate_export([line]), line


# ------------------------------- #821: placeholder provenance in both surfaces
#
# A secret whose own bytes are placeholder-shaped fell inside the class the
# `token-credential` leg admits, because the leg decided by SHAPE and a
# lowercase-named span a leaker wrote and one this kernel wrote are the same
# bytes. Only PROVENANCE separates them, and provenance is what `_reduce`
# already measures and reports as decided spans.
#
# THIS IS A DISCLOSURE AND NOT ONLY A BACKSTOP GAP, which is why both surfaces
# change. Measured under the production vocabulary with nothing regressed
# anywhere, the transformer published `token=/repo<secret-90210904812340981234>`
# as `token=<repo><secret-90210904812340981234>` with its twenty digits intact:
# root substitution consumed the head, the token entry then found no value after
# `token=`, and the tail's only alphabetic word is one the repository vouches
# for, so the ordinary-word check published the line.

# The three rows the module recorded as the residual this leg admits. Each is a
# raw line, the bytes the shipped transformer published for it, and the bytes it
# must publish now. `a` and `secret` are vouched for by the production
# vocabulary and are registered in this file's context so the disclosure is
# reachable here too; without them the ordinary-word check redacts the line for
# an unrelated reason and the rows would assert nothing about provenance.
CLOSED_PLACEHOLDER_SHAPED_SECRET = (
    ("token=/repo<a90210904812340981234>",
     "token=<repo><a90210904812340981234>"),
    ("token=/repo<secret-90210904812340981234>",
     "token=<repo><secret-90210904812340981234>"),
    ("token=/repo <a90210904812340981234>",
     "token=<repo> <a90210904812340981234>"),
)

#: The vocabulary those rows need before the ordinary-word check would have let
#: them publish at all.
_DISCLOSURE_VOCABULARY = frozenset({"token", "a", "secret"})


@pytest.mark.parametrize(
    "raw,previously", CLOSED_PLACEHOLDER_SHAPED_SECRET,
    ids=[raw for raw, _ in CLOSED_PLACEHOLDER_SHAPED_SECRET],
)
def test_a_placeholder_shaped_secret_in_a_token_value_no_longer_publishes(
    raw, previously
):
    """#821, the transformer half. The disclosure, closed at its source.

    BOTH HALVES ARE ASSERTED. `previously` is the exact text the shipped
    transformer published, so the case records what changed rather than only
    that something did, and a run that redacted the line for some unrelated
    reason would not satisfy it: the published form must be the whole-line
    placeholder, which is what failing closed produces.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _DISCLOSURE_VOCABULARY)
    published = K.scrub_line(raw, ctx)
    assert "90210904812340981234" not in published, published
    assert published != previously, published
    assert published == K.UNCLASSIFIED_PLACEHOLDER, published


@pytest.mark.parametrize(
    "raw,previously", CLOSED_PLACEHOLDER_SHAPED_SECRET,
    ids=[raw for raw, _ in CLOSED_PLACEHOLDER_SHAPED_SECRET],
)
def test_the_validator_refuses_the_placeholder_shaped_secret_it_admitted(
    raw, previously
):
    """#821, the validator half. The backstop refuses what it used to admit.

    Asserted over the bytes the shipped transformer PUBLISHED, because that is
    what this validator reads. The transformer no longer emits them, and the
    backstop must refuse them anyway: a regressed transformer is exactly the
    condition under which the backstop is the only thing left.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _DISCLOSURE_VOCABULARY)
    reasons = [
        v["reason"] for v in K.validate_export([previously], roots=ctx.roots)
    ]
    assert reasons == ["token-credential"], (previously, reasons)


# THE TWO CONTROLS THAT MUST STAY GREEN, and they are what forbid the global
# form of this rule.
#
# The first is #812 itself: a value the transformer's own substitutions consumed
# publishes with a placeholder where the value was, and refusing that destroyed
# the evidence extract for a failing run.
KERNEL_WRITTEN_TOKEN_VALUES = (
    ("token=user@example.com", "token=<email>"),
    ("token: 123e4567-e89b-12d3-a456-426614174000", "token: <uuid>"),
)

# The second is a benign public diagnostic that a committed golden pins.
# `bin/cctally-migrations-test` emits `echo "$db_label: <missing>"` and
# `tests/fixtures/migrations/01-fresh-install/expected.txt` retains
# `stats.db: <missing>`. `_reduce` neither creates nor decides that span, so a
# rule applied to the WHOLE LINE would newly redact it. Scoping the rule to the
# value position after a token-credential prefix is what keeps it published.
BENIGN_UNDECIDED_PLACEHOLDER_LINES = (
    "stats.db: <missing>",
    "cache.db: <missing>",
)

#: `stats` and `db` are vouched for by the production vocabulary, measured
#: against `build_known_tokens` over this repository; this file's stand-in does
#: not carry them, so they are registered in the control's context only.
_BENIGN_PLACEHOLDER_VOCABULARY = frozenset({"stats", "db", "cache", "missing"})


@pytest.mark.parametrize("raw,expected", KERNEL_WRITTEN_TOKEN_VALUES)
def test_a_token_value_the_kernel_wrote_still_publishes(raw, expected):
    """#812, which #821 must not undo. The span is DECIDED, so it stays."""
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    published = K.scrub_line(raw, ctx)
    assert published == expected, published
    assert not K.validate_export([published], roots=ctx.roots), published


@pytest.mark.parametrize("line", BENIGN_UNDECIDED_PLACEHOLDER_LINES)
def test_a_benign_undecided_placeholder_line_is_returned_byte_identically(line):
    """#821. The measured reason the rule is scoped rather than global.

    A globally scoped undecided-placeholder rule was proposed first and it is
    wrong: it would newly redact a safe public diagnostic that a committed
    golden pins, and the current production scrub returns this line byte for
    byte.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _BENIGN_PLACEHOLDER_VOCABULARY)
    assert K.scrub_line(line, ctx) == line, K.scrub_line(line, ctx)
    assert not K.validate_export([line], roots=ctx.roots), line


def test_a_token_value_of_an_undeclared_placeholder_name_is_a_violation():
    """#821, the validator's enumeration, at the shape the leg used to admit.

    `token=<secret-payload>` is placeholder-shaped, lowercase-named and
    complete, so no shape rule separates it from the kernel's own output. The
    only thing that does is the NAME, which is why the validator owns a frozen
    enumeration of the transformer's static placeholder names beside itself.
    """
    reasons = [v["reason"] for v in K.validate_export(["token=<secret-payload>"])]
    assert reasons == ["token-credential"], reasons


def test_the_validator_enumerates_the_transformers_static_placeholders():
    """#821. The frozen enumeration, owned beside the validator."""
    assert K.TOKEN_VALUE_PLACEHOLDER_NAMES == frozenset({
        "b64", "credential", "credential-url", "email", "hex", "path", "uuid",
    }), sorted(K.TOKEN_VALUE_PLACEHOLDER_NAMES)


def test_the_validator_placeholder_inventory_matches_the_transformer():
    """#821. The drift test, derived from the kernel rather than transcribed.

    THREE LEGS, none of them a hard-coded list. The replacement literals of the
    live `_TYPED_PATTERNS`, which supplies six names; every `<name>`-shaped
    string CONSTANT in the kernel's source, walked with `ast`, which is what
    supplies `<path>` — written inline in `_substitute_paths` and in no table;
    and nothing else.

    THE SUBSET IS THE ONE REACHABLE IN A TOKEN VALUE POSITION, stated that way
    because the AST leg's `fullmatch` deliberately cannot see the `[<param>]`
    literal the node normalizer writes. `<param>` is reachable only inside a
    pytest node identifier and never in a token value, so excluding it is a
    scoping decision rather than an oversight, and this case asserts that the
    exclusion is the only difference.

    AN UNRESTRICTED SUBSTRING SCAN IS FORBIDDEN, and measured: the kernel's
    source carries more than forty `<…>`-shaped substrings — `<indent>`,
    `<rest>`, `<cls>`, `<msg>` and the rest of the regex named groups, plus the
    literals quoted in its own commentary — none of which is a placeholder.

    EXACT EQUALITY, not containment, and the justification is narrower than an
    earlier draft claimed. `token-credential` is not the only per-line reason;
    `PER_LINE_VIOLATION_REASONS` holds five, and a false positive here replaces
    its own line rather than destroying the export. What exact equality buys is
    that the two surfaces cannot drift: a transformer placeholder missing from
    the validator's list makes the validator refuse the kernel's own output one
    line at a time, and a validator name the transformer never writes admits a
    span nobody vouches for.
    """
    typed = {replacement for _pattern, replacement in K._TYPED_PATTERNS}
    literals = _kernel_placeholder_literals()
    # Non-vacuity per leg, because a derivation that silently stopped finding
    # names would leave this case green and empty.
    assert len(typed) >= 6, typed
    assert "<path>" in literals, literals
    derived = {name[1:-1] for name in typed | literals}
    declared = set(K.TOKEN_VALUE_PLACEHOLDER_NAMES)
    added = sorted(derived - declared)
    missing = sorted(declared - derived)
    assert not added and not missing, (
        "the transformer's placeholder inventory and the validator's "
        "enumeration have drifted. The transformer now writes %r that the "
        "validator does not admit, and the validator admits %r that the "
        "transformer never writes." % (added, missing)
    )
    # `param` is the one placeholder the kernel writes that this subset
    # excludes, and the exclusion is asserted so it cannot become an accident.
    assert "param" not in declared
    assert "[<param>]" in (REPO / "bin" / "_lib_test_evidence.py").read_text(
        encoding="utf-8")


def test_passing_the_production_roots_admits_their_generated_placeholders():
    """#821. Root placeholders are not hard-coded; they come from the caller.

    The kernel cannot report the root names itself, because the caller supplies
    them. `bin/cctally-test-all` is that caller, and the names are read out of
    its embedded evidence driver rather than transcribed. Each one must be
    admitted in a token value when its own `roots` mapping is passed, and
    refused when it is not, or the enumeration would be a second hard-coded
    list wearing the caller's name.
    """
    names = _production_root_names()
    assert len(names) >= 6, names
    roots = {name: f"/opt/{name}" for name in names}
    for name in names:
        line = f"token=<{name}>"
        assert not K.validate_export([line], roots=roots), line
        reasons = [v["reason"] for v in K.validate_export([line])]
        assert reasons == ["token-credential"], (line, reasons)


# ------------------------------------ #820: the prefixed credential spellings
#
# `_` IS A WORD CHARACTER, which is the whole mechanism. `\btoken\b` never
# matches between a prefix and `token`, and the
# `\b(?:bearer|api[_-]?key|authorization)\b` alternation above fails at the
# boundary AFTER `bearer` for the same reason. Four spellings therefore matched
# neither surface: `access_token`, `refresh_token`, `id_token` and
# `bearer_token`.
#
# THE ENUMERATION IS CLOSED AND DELIBERATELY SHORT. `api_token`, `csrf_token`
# and any general `\w+_token` form stay out, and the five spellings stay in the
# dedicated required-separator entry rather than moving into the
# optional-separator three-word alternation. Either widening recreates the
# over-redaction #812 exists to remove.
#
# `id_token` IS A REAL CREDENTIAL IN THIS REPOSITORY rather than incidental
# vocabulary. `bin/build-bench-fixtures.py` writes the official Codex
# `auth.json` shape as `{"id_token": token, "access_token": "a",
# "refresh_token": "r"}`, `bin/_lib_accounts.py` decodes it to obtain the
# account email, and `bin/_lib_codex_hooks.py` reads it from the live
# `auth.json`. Covering two names from one JSON object and not the third would
# be an arbitrary boundary on a privacy surface.
PREFIXED_TOKEN_WORDS = (
    "access_token", "refresh_token", "id_token", "bearer_token",
)
TOKEN_CREDENTIAL_WORDS = ("token",) + PREFIXED_TOKEN_WORDS

#: The transformer's dedicated token entry, as the kernel spells it. Restated
#: here rather than read from `K._TYPED_PATTERNS`, because a case that read the
#: live tuple would agree with whatever pattern the kernel carried, including
#: one that had lost a spelling. Three consumers share it: the anchoring
#: assertion, the transformer-regression mutation, and the canary's
#: single-claimant case. A fourth consumer lives outside this module —
#: `tests/test_test_all_observability.py` mangles the kernel FILE by deleting
#: this entry's source LINE, so that declaration has to move with this one.
TRANSFORMER_TOKEN_ENTRY_PATTERN = (
    r"(?i)\b(?:token|(?:access|refresh|id|bearer)_token)\b\s*[:=]\s*\S+"
)

# Twenty DIGITS, so the value carries no alphabetic word for the ordinary-word
# check to refuse and no other denylist leg to claim: `long-hex` needs 32, and a
# shorter hex value would be refused for its letters rather than by the token
# leg. The same carrier the #812 mutation case uses, for the same reason.
_TOKEN_SECRET = "90210904812340981234"

# The words each prefixed spelling decomposes into under `_WORD_RUN_RE`, which
# excludes `_`. Registered in the affected cases' CONTEXT ONLY: the stand-in
# `KNOWN_TOKENS` vouches for none of them, so without these the ordinary-word
# check refuses the line for an unrelated reason and the case would assert
# nothing about the credential rule.
_PREFIX_VOCABULARY = frozenset({
    "token", "access", "refresh", "id", "bearer", "api", "csrf", "shape",
    "my", "xid", "status",
})


def _token_credential_lines(word: str) -> tuple:
    """One spelling, in every separator and casing the grammar must reach."""
    return (
        f"{word}={_TOKEN_SECRET}",
        f"{word}: {_TOKEN_SECRET}",
        f"{word} = {_TOKEN_SECRET}",
        f"{word} :{_TOKEN_SECRET}",
        f"{word.upper()}={_TOKEN_SECRET}",
        f"{word.title()}: {_TOKEN_SECRET}",
    )


PREFIXED_TOKEN_CREDENTIALS = tuple(
    line
    for word in PREFIXED_TOKEN_WORDS
    for line in _token_credential_lines(word)
)

# The uppercase placeholder-shaped tail, for every spelling. `<SECRET-…>` is a
# name this kernel cannot write, so the leg's scoped case flag refuses it —
# and it must refuse it behind a prefixed spelling exactly as it does behind
# the bare word.
UPPERCASE_HOSTILE_TAILS = tuple(
    f"{word}=<SECRET-{_TOKEN_SECRET}>" for word in TOKEN_CREDENTIAL_WORDS
)

# THE NEGATIVE CONTROLS, which are what bound the enumeration. Each of these
# carries `token` behind an underscore that the enumeration does not name, so
# neither surface may claim it. `my_access_token` and `xid_token` are the two
# that matter most: they show the grammar is anchored on a word boundary before
# the PREFIX and is not a suffix search.
NON_ENUMERATED_TOKEN_WORDS = (
    "api_token", "csrf_token", "shape_token", "my_access_token", "xid_token",
)


#: The word set both surfaces spell, located inside either pattern. `\b` is two
#: characters in the pattern STRING, which is what this reads.
_WORD_SET_RE = re.compile(r"\\b\(\?:(?P<words>.*)\)\\b")


def _token_word_set(pattern: str) -> str:
    found = _WORD_SET_RE.search(pattern)
    assert found, "no `\\b(?:…)\\b` word set in %r" % pattern
    return found.group("words")


def test_both_surfaces_spell_the_same_token_word_set():
    """#820. The stated shared-grammar exception, enforced rather than
    remembered.

    `bin/_lib_test_evidence.py` keeps its transformer and its validator
    deliberately disjoint, with ONE recorded exception: `token-credential`'s
    word and separator are the transformer's own, because a validator whose
    scope is narrower than the transformer's misses regressions the transformer
    would publish and one that is broader refuses exports the transformer
    legitimately published. Until #820 that exception was carried by two
    comments and by nothing that could fail, and #821 raised the count of
    spellings from two to four.

    IT IS THE DEFECT CLASS #820 ITSELF IS. `_` is a word character, so the two
    surfaces agreed on `\btoken\b` and both missed `access_token` — and either
    one could have been widened alone, in which case the other would have gone
    on missing it with no case anywhere able to see the difference. Comparing
    the two word sets directly is what makes that impossible.

    NON-VACUITY IS ASSERTED SEPARATELY, because two patterns that had both lost
    the alternation would still be equal to each other.
    """
    spellings = {
        "transformer entry": TRANSFORMER_TOKEN_ENTRY_PATTERN,
        "transformer value prefix": K._TOKEN_VALUE_PREFIX_RE.pattern,
        "validator leg": dict(K._FORBIDDEN)["token-credential"].pattern,
        "validator name prefix": K._TOKEN_VALUE_NAME_PREFIX_RE.pattern,
    }
    # FOUR SPELLINGS, not two. #821 added a value-position scanner to each
    # surface, and neither can be composed out of the pattern beside it: the
    # transformer's entry consumes the whole value and so cannot report where
    # the value begins, and the validator's leg ends in its own value class.
    # Four copies of one word set is exactly the shape a drift test exists for.
    sets = {name: _token_word_set(pattern)
            for name, pattern in spellings.items()}
    assert len(set(sets.values())) == 1, sets
    transformer = sets["transformer entry"]
    for word in PREFIXED_TOKEN_WORDS:
        prefix = word[: -len("_token")]
        assert prefix in transformer, (word, transformer)
    assert "token|" in transformer, transformer
    # And the live transformer really carries the pattern this constant states,
    # so the comparison is against the shipped tuple and not only against a
    # literal typed in this module.
    assert TRANSFORMER_TOKEN_ENTRY_PATTERN in [
        pattern.pattern for pattern, _replacement in K._TYPED_PATTERNS
    ]


@pytest.mark.parametrize("line", PREFIXED_TOKEN_CREDENTIALS)
def test_a_prefixed_token_credential_is_reduced_to_the_placeholder(line):
    """#820. The transformer half, at the typed-substitution seam.

    The whole line is one credential assignment, so the reduction consumes it
    and reports one decided span over the placeholder. Asserting the span as
    well as the text is what distinguishes a substitution from a line the
    reduction merely left alone and some later rule redacted.
    """
    reduced, spans = K._reduce(line, _ctx())
    assert reduced == "<credential>", (line, reduced)
    assert spans == ((0, len("<credential>")),), (line, spans)


@pytest.mark.parametrize("line", PREFIXED_TOKEN_CREDENTIALS)
def test_the_validator_refuses_a_prefixed_token_credential(line):
    """#820. The validator half, on its own terms and with no other leg."""
    reasons = [v["reason"] for v in K.validate_export([line])]
    assert reasons == ["token-credential"], (line, reasons)


@pytest.mark.parametrize("line", UPPERCASE_HOSTILE_TAILS)
def test_an_uppercase_placeholder_tail_is_refused_behind_every_spelling(line):
    """#820. The scoped case flag, exercised for all five spellings.

    A leading `(?i)` applies to the whole pattern, including the run and the
    lookahead, so it would read `<SECRET-…>` as a complete placeholder, consume
    it and admit the line. The kernel writes placeholder names in lowercase
    only, so refusing this costs nothing — and the refusal has to hold behind a
    prefixed spelling as much as behind the bare word.
    """
    reasons = [v["reason"] for v in K.validate_export([line])]
    assert reasons == ["token-credential"], (line, reasons)


@pytest.mark.parametrize("word", NON_ENUMERATED_TOKEN_WORDS)
def test_a_non_enumerated_token_prefix_is_not_a_credential(word):
    """#820 negative control. The enumeration is closed in both surfaces."""
    line = f"{word}={_TOKEN_SECRET}"
    reduced, spans = K._reduce(line, _ctx())
    assert reduced == line, (line, reduced)
    assert spans == (), (line, spans)
    assert not K.validate_export([line]), line
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _PREFIX_VOCABULARY)
    assert K.scrub_line(line, ctx) == line, line


@pytest.mark.parametrize(
    "line",
    tuple(f"{word} status" for word in PREFIXED_TOKEN_WORDS)
    + tuple(f"{word}=" for word in PREFIXED_TOKEN_WORDS),
)
def test_a_prefixed_spelling_without_a_value_is_still_published(line):
    """#820 negative control. The separator and a non-empty value stay
    required, so the residual class #812 accepted is unchanged for the four new
    spellings as well as for the bare word."""
    reduced, spans = K._reduce(line, _ctx())
    assert reduced == line, (line, reduced)
    assert spans == (), (line, spans)
    assert not K.validate_export([line]), line
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _PREFIX_VOCABULARY)
    assert K.scrub_line(line, ctx) == line, line


# The transformer's OWN placeholder language, reached through `_reduce` rather
# than written by hand. `_reduce` substitutes roots first and then runs the
# typed patterns in order, so an email, a UUID and a root-prefixed path are all
# consumed and marked decided before the token entry runs; the residual `token=`
# then matches no transformer pattern at all, and the published line carries a
# placeholder where its value was.
TOKEN_CARRIED_PLACEHOLDERS = (
    "token=user@example.com",
    "token: 123e4567-e89b-12d3-a456-426614174000",
    "token=/repo/bin/cctally-test-all",
)


@pytest.mark.parametrize("line", TOKEN_CARRIED_PLACEHOLDERS)
def test_the_validator_admits_the_placeholder_the_transformer_writes(line):
    """#812. The validator must not refuse the kernel's own output.

    The leg's value class shipped as `[^\\s]`, which matches `<`, so every one
    of these lines was refused on the strength of the placeholder the kernel
    itself had just written. `token-credential` is a CONTENT leg, so that
    refusal was wholesale — see the sibling case below.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    published = K.scrub_line(line, ctx)
    assert published.startswith("token"), published
    assert "<" in published, published
    assert not K.validate_export([published], roots=ctx.roots), published


# The leg spells the transformer's placeholder GRAMMAR twice — once in its
# leading run, `(?:<[a-z][a-z0-9-]*>|\s)*`, and once in its lookahead — so every
# name the transformer can write has to satisfy both. The three examples above
# are examples; this is the inventory, and it is DERIVED so that a name added
# later is covered without anybody remembering to add a row. The production
# vocabulary vouches for `a`, `secret`, `repo` and `email`, measured against
# `build_known_tokens` over this repository, which is what makes the leak rows
# further down reachable on a real run rather than only under a fixture context.
_PLACEHOLDER_LITERAL_RE = re.compile(r"<[a-z][a-z0-9-]*>")
# `bin/cctally-test-all` is a Bash script that embeds its evidence driver as one
# single-quoted string its `_ev_bridge` function prints (#940 C11 removed the
# `EVPY` here-document), so the production root names are read out of that
# program's Python rather than out of the shell.
_EV_BRIDGE_START = "_ev_bridge() {\n    printf '%s\\n' '"


def _production_root_names():
    """The `roots` keys `bin/cctally-test-all` injects, read from its source."""
    text = (REPO / "bin" / "cctally-test-all").read_text(encoding="utf-8")
    assert _EV_BRIDGE_START in text, "bin/cctally-test-all no longer defines _ev_bridge"
    bridge = text.split(_EV_BRIDGE_START, 1)[1].split("'\n}\n", 1)[0].replace("'\\''", "'")
    for node in ast.walk(ast.parse(bridge)):
        if isinstance(node, ast.FunctionDef) and node.name == "_roots":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Dict):
                    return [
                        key.value for key in sub.keys
                        if isinstance(key, ast.Constant)
                        and isinstance(key.value, str)
                    ]
    raise AssertionError("bin/cctally-test-all no longer defines _roots()")


def _kernel_placeholder_literals():
    """Every `<name>`-shaped string constant in the kernel's own source."""
    source = (REPO / "bin" / "_lib_test_evidence.py").read_text(encoding="utf-8")
    return {
        node.value for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and _PLACEHOLDER_LITERAL_RE.fullmatch(node.value)
    }


def test_the_leg_admits_every_placeholder_name_the_kernel_can_write():
    """#821. The coupling between the leg's run and the transformer's placeholder
    grammar, asserted over the INVENTORY rather than over three examples.

    WHY THIS IS NOT COVERED BY THE THREE EXAMPLES ABOVE. The leg spells the
    grammar twice, as `<[a-z][a-z0-9-]*>` in the leading run and again in the
    lookahead: a lowercase letter, then lowercase letters, digits and hyphens.
    Every name the kernel writes today satisfies both, so the coupling is LATENT
    and no behavioural case can see it. A name carrying any other character — a
    `<repo_root>` adopted later — satisfies neither, and the leg then finds a raw
    `<` where the placeholder was and begins refusing legitimate published output
    one line at a time. The negative control at the end measures exactly that, so
    this case states the hazard rather than describing it.

    THE TWO HALVES FAIL IN OPPOSITE DIRECTIONS, so both are asserted against the
    same inventory. Measured on the shipped kernel: narrowing the LOOKAHEAD alone
    to `[a-z][a-z0-9]*` refuses `token=<credential-url>`, which is a false
    positive against the kernel's own output. Narrowing the RUN alone to the same
    class admits `token=<credential-url>` and also admits
    `token=<credential-url>90210904812340981234`, which is a DISCLOSURE — the run
    can no longer step over the placeholder to reach the raw tail behind it. So
    the first loop below asserts every inventory placeholder is admitted alone,
    which bounds the lookahead, and the second asserts a raw secret attached to
    each one is refused, which bounds the run.

    HOW THE INVENTORY IS DERIVED, in three legs, none of them a hard-coded list:
    the replacement literals of `K._TYPED_PATTERNS`, read from the live tuple;
    every `<name>`-shaped string constant in the kernel's source, walked with
    `ast`, which is what supplies `<path>` — written inline in
    `_substitute_paths` and in no table; and the `roots` keys
    `bin/cctally-test-all` injects into the production `ScrubContext`, walked out
    of its `_ev_bridge` program, which is what supplies `<private-tmp>`,
    `<runner-temp>` and `<tmpdir>`. The kernel cannot report the root names
    itself, because the caller supplies them.

    EACH LEG IS GUARDED AGAINST CONTRIBUTING NOTHING, because a derivation that
    silently stops finding names would leave this case green and empty. The leg
    is asserted directly as well as through `validate_export`, so a name admitted
    only because some other leg happened not to fire is not counted as passing.
    """
    typed = {replacement for _pattern, replacement in K._TYPED_PATTERNS}
    literals = _kernel_placeholder_literals()
    roots = _production_root_names()
    assert len(typed) >= 6, typed
    assert "<path>" in literals, literals
    assert len(roots) >= 6, roots
    inventory = sorted(typed | literals | {"<%s>" % name for name in roots})
    assert len(inventory) >= 13, inventory

    leg = dict(K._FORBIDDEN)["token-credential"]
    # #821 made the VALIDATOR'S verdict depend on the placeholder's NAME as well
    # as its shape, and a root name is the caller's to state, so the caller's own
    # mapping is supplied here exactly as `bin/cctally-test-all` supplies it.
    # The leg-level assertion below is unchanged and still shape-only.
    supplied_roots = {name: f"/opt/{name}" for name in roots}
    for placeholder in inventory:
        assert _PLACEHOLDER_LITERAL_RE.fullmatch(placeholder), (
            "the kernel can write a placeholder the leg cannot spell, so the leg "
            "will refuse the transformer's own output: %r" % placeholder
        )
        for template in ("token=%s", "token: %s", "token =%s"):
            line = template % placeholder
            assert not leg.search(line), (
                "the token leg refuses a placeholder this kernel writes: %r"
                % line
            )
            assert not K.validate_export([line], roots=supplied_roots), line
        # The run must be able to step OVER the placeholder to reach a raw tail
        # behind it, or a secret attached to the kernel's own substitution is
        # admitted. The digits are twenty, which no other denylist leg matches.
        leak = "token=%s90210904812340981234" % placeholder
        reasons = [v["reason"] for v in K.validate_export([leak])]
        assert reasons == ["token-credential"], (leak, reasons)

    # The negative control, which is what makes the loop above mean something: a
    # name outside the leg's character class IS refused when it stands alone, so
    # the drift this case exists to catch is real and reachable.
    assert leg.search("token=<repo_root>"), (
        "the leg accepts a name with an underscore, so this case would not "
        "notice the transformer adopting one"
    )


def test_one_admitted_placeholder_line_does_not_refuse_the_whole_export():
    """#812. What the leg's false positive actually cost.

    When the false positive shipped, `token-credential` was not in
    `PER_LINE_VIOLATION_REASONS`, so a violation on one benign line did not
    degrade to that line: it refused the entire export and the operator got no
    failure extract at all for the run. That is why this case pins the
    whole-export outcome rather than the single line's, and the whole-export
    outcome is what the value class fixed.

    #769 S7 filed the reason in that set, so the same false positive would now
    cost one replaced line instead of the file. The value class is still the
    fix, because a benign line this validator refuses is a benign line the
    operator does not get either way, and the outcome asserted below — the leg
    admitting the line outright, with nothing replaced — is the stronger of the
    two.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    corpus = [
        "FAIL: <path> golden diverged",
        K.scrub_line("token=user@example.com", ctx),
        "1 failed, 100 passed in 45.67s",
    ]
    assert corpus[1] == "token=<email>", corpus[1]
    violations = K.validate_export(corpus, roots=ctx.roots)
    lines, record = K.apply_validation_redactions(
        corpus, violations, roots=ctx.roots)
    assert not violations, violations
    assert record["refused"] is False, record
    assert record["refusal"] is None, record
    assert lines == corpus


# The four shapes a bare `[^\s<]` value class admitted, with the transformer
# behaving exactly as shipped. `_reduce` substitutes the roots and then runs the
# typed patterns in order, so a value whose HEAD is a root, an email or a UUID is
# consumed and marked decided; the token entry then finds no value after `token=`
# and does not match; and the raw tail survives to the export. A pure-digit tail
# carries no alphabetic word, so the ordinary-word check has nothing to refuse
# and the line publishes. Nothing regressed in either surface to reach any of
# them, which is why the refusal has to come from the validator's own leg.
TOKEN_SECRET_BEHIND_A_PLACEHOLDER = (
    ("token=/repo90210904812340981234", "token=<repo>90210904812340981234"),
    ("token=user@example.com90210904812340981234",
     "token=<email>90210904812340981234"),
    ("token=123e4567-e89b-12d3-a456-426614174000-90210904812340981234",
     "token=<uuid>-90210904812340981234"),
    ("token=/Users/testuser90210904812340981234",
     "token=<home>90210904812340981234"),
)


@pytest.mark.parametrize("raw,published", TOKEN_SECRET_BEHIND_A_PLACEHOLDER)
def test_a_secret_behind_a_placeholder_head_is_refused(raw, published):
    """#812. A raw secret sitting behind the transformer's own placeholder.

    The value class may admit a run of COMPLETE placeholders, because that run
    is what the transformer legitimately writes. It may not admit raw bytes
    AFTER the run, and these four rows are why: each one publishes a
    twenty-digit secret in full, and a value class that stopped at the first
    `<` admitted every one of them.

    Both halves are asserted, because the case is only about the validator if
    the transformer really published the secret first.

    #769 S7 filed `token-credential` in `PER_LINE_VIOLATION_REASONS`, so the
    refusal now costs this line rather than the whole export. The redaction
    outcome is asserted as a third half: a leg refusing a line is not the same
    event as a file being withheld, and what the operator needs from these four
    rows is that the twenty digits are replaced while the rest of the extract
    still publishes.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    assert K.scrub_line(raw, ctx) == published
    assert "90210904812340981234" in published, published
    violations = K.validate_export([published], roots=ctx.roots)
    reasons = [v["reason"] for v in violations]
    assert reasons == ["token-credential"], reasons
    lines, record = K.apply_validation_redactions(
        [published], violations, roots=ctx.roots)
    assert record["refused"] is False, record
    assert lines == [
        "[REDACTED: line refused by the validator: token-credential]"
    ], lines
    assert "90210904812340981234" not in record["notice"], record["notice"]


# The same leak class with WHITESPACE between the consumed head and the raw tail.
# The mechanism is the one the four rows above use, and the byte that separates
# the placeholder from the secret is the only difference: a space or a tab rather
# than a digit or a punctuation mark. A run that could absorb only complete
# placeholders stopped at that byte, the value class was never reached, and the
# published line carried the twenty digits past this validator. The run absorbs
# whitespace as well now, so the value class is reached across it.
#
# The tab row is built with an escape rather than a literal so the separator is
# visible in the source.
TOKEN_SECRET_BEHIND_WHITESPACE = (
    ("token=/repo 90210904812340981234", "token=<repo> 90210904812340981234"),
    ("token=/repo\t90210904812340981234", "token=<repo>\t90210904812340981234"),
    ("token=user@example.com 90210904812340981234",
     "token=<email> 90210904812340981234"),
    ("token=123e4567-e89b-12d3-a456-426614174000 90210904812340981234",
     "token=<uuid> 90210904812340981234"),
    ("token=/Users/testuser 90210904812340981234",
     "token=<home> 90210904812340981234"),
)


@pytest.mark.parametrize("raw,published", TOKEN_SECRET_BEHIND_WHITESPACE)
def test_a_secret_behind_a_placeholder_and_whitespace_is_refused(raw, published):
    """#821. A raw secret one whitespace byte behind the kernel's own placeholder.

    #769 S7 recorded this shape as an admitted hole in the PUBLISHED OUTPUT
    rather than only in this backstop, and left it open. It is closed here by
    letting the value class's leading run absorb whitespace as well as complete
    placeholders, so the raw byte after the whitespace is reached.

    Both halves are asserted, because the case is only about the validator if the
    transformer really published the secret first: the transformer's substitution
    consumes `/repo`, `user@example.com`, the UUID or the home root, its token
    entry then finds no value after `token=`, and a pure-digit tail carries no
    alphabetic word for the ordinary-word check to refuse. Nothing is regressed
    in either surface to reach any of these five.

    The redaction outcome is asserted as a third half for the reason the sibling
    case above gives: what the operator needs is that the twenty digits are
    replaced while the rest of the extract still publishes.

    MUTATION EVIDENCE. Removing the `|\\s` branch from the leg's leading run
    reds all five rows: the validator admits every published line and the twenty
    digits survive into the export.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    assert K.scrub_line(raw, ctx) == published
    assert "90210904812340981234" in published, published
    violations = K.validate_export([published], roots=ctx.roots)
    reasons = [v["reason"] for v in violations]
    assert reasons == ["token-credential"], reasons
    lines, record = K.apply_validation_redactions(
        [published], violations, roots=ctx.roots)
    assert record["refused"] is False, record
    assert lines == [
        "[REDACTED: line refused by the validator: token-credential]"
    ], lines
    assert "90210904812340981234" not in record["notice"], record["notice"]


def test_the_validator_separator_scope_equals_the_transformers():
    """#812. The two surfaces must accept the same separators.

    A validator whose separator scope is narrower than the transformer's misses
    a regression the transformer would publish, and a broader one refuses
    exports the transformer legitimately published, so the scopes are equal on
    purpose. The leg spelled its whitespace class `[ \\t]` while the transformer
    used `\\s`, and a non-breaking space fell through the gap: the
    transformer matched this line, no other leg here caught it, and the
    validator admitted it. The separator is built with `chr` so this file
    stays ASCII.
    """
    nbsp = chr(0xA0)
    line = "token%s=%sSECRETVALUE" % (nbsp, nbsp)
    reduced, _spans = K._reduce(line, _ctx())
    assert reduced == "<credential>", reduced
    reasons = [v["reason"] for v in K.validate_export([line])]
    assert reasons == ["token-credential"], reasons


# The `<`-attach form of the same leak class: the byte between the consumed head
# and the raw tail is a `<` that opens no complete placeholder. b8402d5d7 recorded
# this shape as an admitted hole in the PUBLISHED output and left it open, because
# a run that could absorb only complete placeholders and whitespace stopped at
# that `<` and the value class `[^\s<]` could not match a `<` either. The value
# class is now "a byte that is not whitespace and does not open a complete
# placeholder", so the run stops at the `<` and the value class matches it.
TOKEN_SECRET_BEHIND_A_BRACKET = (
    ("token=/repo<90210904812340981234", "token=<repo><90210904812340981234"),
    ("token=user@example.com<90210904812340981234",
     "token=<email><90210904812340981234"),
    ("token=123e4567-e89b-12d3-a456-426614174000<90210904812340981234",
     "token=<uuid><90210904812340981234"),
    ("token=/Users/testuser<90210904812340981234",
     "token=<home><90210904812340981234"),
)


@pytest.mark.parametrize("raw,published", TOKEN_SECRET_BEHIND_A_BRACKET)
def test_a_secret_behind_a_placeholder_and_a_bracket_is_refused(raw, published):
    """#821. A raw secret one `<` behind the kernel's own placeholder.

    b8402d5d7 measured this shape, recorded it in source as an open disclosure
    and closed only the whitespace-attach sibling. It is closed here by the value
    class, which now refuses a `<` that opens no complete placeholder while still
    admitting one that does.

    Both halves are asserted, because the case is only about the validator if the
    transformer really published the secret first: the transformer's substitution
    consumes `/repo`, `user@example.com`, the UUID or the home root, its token
    entry then finds no value after `token=`, and a pure-digit tail carries no
    alphabetic word for the ordinary-word check to refuse. Nothing is regressed
    in either surface to reach any of these four.

    The redaction outcome is asserted as a third half for the reason the two
    sibling cases above give: what the operator needs is that the twenty digits
    are replaced while the rest of the extract still publishes.

    MUTATION EVIDENCE. Reverting the value class from
    `(?!<[a-z][a-z0-9-]*>)[^\\s]` to `[^\\s<]` reds all four rows: the validator
    admits every published line and the twenty digits survive into the export.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    assert K.scrub_line(raw, ctx) == published
    assert "90210904812340981234" in published, published
    violations = K.validate_export([published], roots=ctx.roots)
    reasons = [v["reason"] for v in violations]
    assert reasons == ["token-credential"], reasons
    lines, record = K.apply_validation_redactions(
        [published], violations, roots=ctx.roots)
    assert record["refused"] is False, record
    assert lines == [
        "[REDACTED: line refused by the validator: token-credential]"
    ], lines
    assert "90210904812340981234" not in record["notice"], record["notice"]


# THE SINGLE CLASS THIS LEG ADMITS: a value made only of complete
# placeholder-shaped spans and whitespace, the empty value included. These are
# what the transformer legitimately writes when a substitution consumed the whole
# value, so refusing them would refuse the kernel's own output. Their reduced
# forms differ from one another — `token=<repo> <path>` reduces to
# `<credential> <path>` and `token=<a> <b>` to a whole-line redaction — so only
# the validator's verdict is asserted for the group, which is the property under
# test.
ADMITTED_PLACEHOLDER_AND_WHITESPACE_VALUES = (
    "token=",
    "token:",
    "token: ",
    "token=  ",
    "token=<email>",
    "token: <uuid>",
    "token=<repo><path>",
    "token=<repo> <path>",
    "token=<uuid> ",
)

#: The two members of the tuple above whose placeholder names are ROOT names
#: rather than static ones. They are admitted only when the caller's own `roots`
#: mapping is passed, because #821 compares the exact rendered literal and the
#: kernel cannot report a name its caller supplies.
_ROOT_NAMED_ADMITTED_VALUES = frozenset({
    "token=<repo><path>",
    "token=<repo> <path>",
})

# The nearest refused shapes, kept beside the admitted class because the class is
# only bounded if its boundary is asserted too. The first four present a complete
# run — placeholders and whitespace — and then a raw byte, which is the shape the
# value class exists to refuse. The last seven were ADMITTED until the
# value class stopped requiring a byte outside `[\s<]`: each one presents a `<`
# that opens no complete placeholder, and `token=<90210904812340981234` is the
# published half of `TOKEN_SECRET_BEHIND_A_BRACKET` with its head already
# consumed.
REFUSED_BRACKET_VALUES = (
    "token=<repo>90210904812340981234",
    "token=<a>x",
    "token=<repo> 90210904812340981234",
    "token=<uuid> .",
    "token=<90210904812340981234",
    "token=<secretpayload",
    "token=<SECRET",
    "token=<Ab9!x",
    "token=<>",
    "token=<1abc>",
    "token=<a><b",
)

# THE AXIS THE CASE FLAG DECIDES, and the reason the whole suite used to pass
# under both spellings of it. `REFUSED_BRACKET_VALUES` above carries
# `token=<SECRET` without a closing bracket, which every form of the leg has
# refused; the boundary that a leading `(?i)` moved is the TERMINATED form. With
# the flag applied to the whole pattern, `<[a-z][a-z0-9-]*>` matched
# case-insensitively, so the leg treated each of these as a complete placeholder,
# consumed it in the leading run, found no byte after it and admitted the line.
# This kernel writes placeholder names in lowercase only — see
# `test_the_leg_admits_every_placeholder_name_the_kernel_can_write` — so none of
# these is output the transformer can produce, and refusing them costs nothing.
#
# MUTATION EVIDENCE. Respelling the leg's `(?i:\btoken\b)` as a leading `(?i)`
# admits all eight and reds
# `test_the_admitted_residual_is_a_value_of_placeholders_and_whitespace_only`.
REFUSED_UPPERCASE_PLACEHOLDER_VALUES = (
    "token=<A>",
    "token=<SECRET>",
    "token=<Email>",
    "token=<UUID>",
    "token=<Tmp>",
    "token=<Secret-payload>",
    "token=<repo><SECRET>",
    "token=<repo> <Email>",
)

# THE RESIDUAL THAT REACHES THE PUBLISHED OUTPUT, and the reason issue #821 is a
# disclosure rather than only a gap in this backstop. A secret that is itself
# shaped like a placeholder falls inside the admitted class, so the leg cannot
# refuse it without enumerating the transformer's placeholder NAMES. It is
# reachable with the production vocabulary and with nothing regressed in either
# surface: the head is consumed, the token entry finds no value after `token=`,
# and the tail's only alphabetic word is one the repository vouches for, so the
# ordinary-word check publishes the line. Measured admitted by every form of this
# leg — 135384cd3's, b8402d5d7's and this one — so this edit neither opens nor
# closes it.
PREVIOUSLY_DISCLOSED_PLACEHOLDER_SHAPED_SECRET = (
    ("token=/repo<a90210904812340981234>",
     "token=<repo><a90210904812340981234>"),
    ("token=/repo<secret-90210904812340981234>",
     "token=<repo><secret-90210904812340981234>"),
    ("token=/repo <a90210904812340981234>",
     "token=<repo> <a90210904812340981234>"),
)

# THE UPPERCASE HALF OF THAT DISCLOSURE, which a leading `(?i)` admitted and the
# scoped `(?i:\btoken\b)` refuses. These are the same mechanism as the rows above
# — a substitution consumes the value's head, the token entry then finds no value
# after `token=`, and the tail's alphabetic word is one the repository vouches for
# — with an uppercase letter in the tail's name. The four heads are the four
# substitution sources `_reduce` runs before the token entry: a root prefix, an
# email, a UUID and the home root. The name casings are all-caps, initial-caps and
# a single capital, so no one spelling carries the case.
#
# BOTH HALVES ARE ASSERTED because neither proves the other: the published text
# proves the secret actually reaches the output with nothing regressed in either
# surface, and the validator's verdict proves this leg is what refuses it.
#
# MUTATION EVIDENCE. Respelling the leg's `(?i:\btoken\b)` as a leading `(?i)`
# admits all four — measured `reasons == []` for each — and reds
# `test_the_admitted_residual_is_a_value_of_placeholders_and_whitespace_only`.
PREVIOUSLY_DISCLOSED_UPPERCASE_PLACEHOLDER_SECRET = (
    ("token=/repo<A90210904812340981234>",
     "token=<repo><A90210904812340981234>"),
    ("token=user@example.com<SECRET-90210904812340981234>",
     "token=<email><SECRET-90210904812340981234>"),
    ("token=123e4567-e89b-12d3-a456-426614174000<Secret-90210904812340981234>",
     "token=<uuid><Secret-90210904812340981234>"),
    ("token=/Users/testuser<Repo90210904812340981234>",
     "token=<home><Repo90210904812340981234>"),
)


def test_the_admitted_residual_is_a_value_of_placeholders_and_whitespace_only():
    """#812 accepted residual, recorded plainly, narrowed to ONE class by #821.

    Bounding the residual is this case's entire purpose, so the class the leg
    admits is asserted here and the nearest refused shapes are asserted beside
    it.

    THIS CASE HAS BEEN NAMED WRONGLY TWICE, and both names were corrected against
    measurement rather than against argument. It said "a token value that begins
    with a bracket", which is not what it bounds, because
    `token=<repo>90210904812340981234` begins with `<` and is refused. It then
    said "a token value with no reachable raw byte", which described the
    mechanism correctly but named no class, because at that point the leg admitted
    two unrelated groups: values the transformer legitimately writes, and values
    whose leading run stopped at a `<` that opened no complete placeholder. The
    second group is refused now, so one class remains and the name states it.

    WHAT THE TUPLE ENTRY ADMITS is a value made only of complete LOWERCASE-NAMED
    placeholder-shaped spans and whitespace, the empty value included. Measured
    over 66,430 values built from `<`, `>`, `a`, `1`, `-`, space, tab, `x` and `.`
    at every length up to five, compared with a reachability model of the leading
    run written independently of the regex: no disagreement, and no admitted value
    outside that one class. 9,159 of those values were admitted before that change
    and are refused now, and none moved the other way.

    THE ENTRY IS NO LONGER THE WHOLE LEG (#821), so the class above is what the
    regex admits rather than what `validate_export` publishes.
    `_token_value_names_an_unknown_placeholder` runs after every entry in
    `_FORBIDDEN` and reports the same reason for a value whose spans are complete
    and lowercase-named but whose NAMES the validator's enumeration and the
    caller's `roots` do not carry. `token=<secret-payload>` is therefore a
    violation now, and `token=<repo><path>` is admitted only when the caller
    passes the mapping that names `repo` — both asserted below.

    THE CASE OF THE PLACEHOLDER NAME IS PART OF THE CLASS, and the suite did not
    bound it until `REFUSED_UPPERCASE_PLACEHOLDER_VALUES` and
    `PREVIOUSLY_DISCLOSED_UPPERCASE_PLACEHOLDER_SECRET` were asserted here. A
    leading `(?i)` applies to the whole pattern, so the run and the lookahead
    matched `<A>`, `<SECRET>` and `<Email>` as complete placeholders although this
    kernel writes lowercase names only; the leg then consumed such a span and
    admitted the line. Every case in this module passed under both spellings,
    which is why the characterization above and the module comment beside the leg
    both recorded a property nothing measured. Extending the alphabet above with a
    single uppercase `A` gives 111,111 values, of which 95 are decided differently
    by the two spellings, all 95 admitted under the leading `(?i)` and refused
    under the scoped one.

    NO SHAPE RULE COULD CLOSE THE LOWERCASE SUBSET, and only that subset, because
    a lowercase-named placeholder-shaped span a leaker wrote and one this kernel
    wrote are the same bytes. Scoping the case flag IS a shape rule and it closed
    the rest of the class. #821 closed the subset with something that is not a
    shape rule: the validator enumerates the transformer's placeholder NAMES and
    takes the dynamic root names from the caller's own mapping, and the
    transformer refuses a placeholder-shaped span `_reduce` did not write.

    THE CLASS REACHED THE PUBLISHED OUTPUT, which is why #821 was a disclosure and
    not only a gap in this backstop, and
    `PREVIOUSLY_DISCLOSED_PLACEHOLDER_SHAPED_SECRET` is asserted here so the
    statement stays measured rather than argued. A secret whose own bytes are
    placeholder-shaped published in full when a substitution had consumed the
    value's head and the tail's alphabetic component was a word the repository
    vouches for. NOT every form of this leg admitted those three rows:
    `b2385f688`'s `(?i)\\btoken\\b[ \\t]*[:=][ \\t]*[^\\s]` refuses all
    three, incidentally rather than by separating leak from legitimate output,
    because that value class also refuses the kernel's own `token=<email>` — the
    #812 false positive. `f2a8e4309`'s `[^\\s<]` is what opened them, and
    `135384cd3`, `b8402d5d7` and `253190e98` admitted them until #821. The scoped
    case flag closed the uppercase-named counterparts and left these three; both
    groups are now refused by the transformer at the source and by this surface as
    a backstop, which is why they are asserted together below.

    For a value the transformer reduces to `<credential>` in full, what this
    backstop decides never reaches an export, and that is asserted for the two
    members of the class that carry no consumed head.
    """
    roots = _ctx().roots
    for line in ADMITTED_PLACEHOLDER_AND_WHITESPACE_VALUES:
        # The root-named members need the caller's mapping, because #821
        # compares the exact rendered literal and a root name is the caller's
        # to state. Every other member is admitted with no roots at all.
        supplied = roots if line in _ROOT_NAMED_ADMITTED_VALUES else None
        assert not K.validate_export([line], roots=supplied), (
            "the leg refuses a value the transformer legitimately writes, and "
            "the residual recorded in bin/_lib_test_evidence.py no longer holds "
            "for %r" % line
        )
        if supplied is not None:
            # And the same line WITHOUT the roots is refused, so the admission
            # above is the caller's mapping and not a name admitted anyway.
            assert K.validate_export([line]), line
    for line in REFUSED_BRACKET_VALUES + REFUSED_UPPERCASE_PLACEHOLDER_VALUES:
        reasons = [v["reason"] for v in K.validate_export([line])]
        assert reasons == ["token-credential"], (line, reasons)
    # The two members with no consumed head: the transformer removes the whole
    # value, so what this backstop decides about them never reaches an export.
    for line in ("token=<secret-payload>", "token=<repo><path>"):
        assert K.scrub_line(line, _ctx()) == "<credential>", line
    # `a` and `secret` are registered here because this file's fixture
    # vocabulary does not carry them and the production one does: measured
    # against `build_known_tokens` over this repository, both are vouched for,
    # which is why the disclosure was reachable on a real run and not only under
    # a constructed context. Without them the transformer redacts the whole line
    # for want of a known word, so the rows would assert nothing about the leg.
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token", "a", "secret"})
    for raw, previously in (
        PREVIOUSLY_DISCLOSED_PLACEHOLDER_SHAPED_SECRET
        + PREVIOUSLY_DISCLOSED_UPPERCASE_PLACEHOLDER_SECRET
    ):
        # BOTH HALVES, and they are different claims. The transformer no longer
        # publishes the bytes at all, which is what #821 closed at the source;
        # and this leg refuses those bytes anyway, which is what the backstop
        # owes when the transformer has regressed.
        published = K.scrub_line(raw, ctx)
        assert published == K.UNCLASSIFIED_PLACEHOLDER, (raw, published)
        assert "90210904812340981234" not in published, published
        reasons = [
            v["reason"] for v in K.validate_export([previously], roots=ctx.roots)
        ]
        assert reasons == ["token-credential"], (raw, previously, reasons)


def test_the_token_leg_quantifies_whitespace_after_the_separator_exactly_once():
    """#821. The leg's cost is linear, and this is the only case that pins it.

    THE PROPERTY UNDER TEST IS A COST, NOT A VERDICT, and it therefore cannot be
    stated as an input and an expected answer. b8402d5d7 gave the leading run a
    `\\s` branch while a separate `\\s*` still stood between `[:=]` and the run,
    so the two quantifiers overlapped: a line carrying only whitespace after the
    separator gave the engine no terminator and it retried every way of splitting
    that whitespace between them. Measured on `token=` followed by N spaces, the
    cost then grew about fourfold per doubling of N — 375 us at 200 spaces and
    156,210 us at the 4,090 that fill `MAX_LINE_BYTES`, which is about 375
    seconds for a `GLOBAL_LINE_CAP`-sized extract of such lines, so the operator
    would lose the failure extract to a six-minute scan. Deleting the redundant
    `\\s*` returns the cost to linear: 6.7 us and 119 us for the same two lines,
    and 0.29 seconds for the whole extract. The two forms are verdict-identical
    over all 66,430 values the case above enumerates, so no assertion about an
    admitted or refused line can tell them apart.

    WHAT IS ASSERTED IS A STRUCTURAL PROXY FOR A TIMING PROPERTY, not a timing
    measurement, and it is stated that way because a reader who mistakes it for
    one will trust it further than it goes. A wall-clock assertion was considered
    and not written, because a duration ceiling in a module that runs under
    `xdist` on a shared runner fails on a loaded machine. So this case cannot
    observe the cost at all; it observes the one pattern shape that produces
    the cost.

    THE PROXY IS THE WHOLE SEGMENT, not the junction before the run. An earlier
    form asserted only that `[:=]` is not followed by `\\s`, and that guard is
    evaded by one token: `(?:<[a-z][a-z0-9-]*>|\\s)*\\s*(?!<…>)` puts the
    redundant quantifier AFTER the run rather than before it, and the overlap and
    the cost are identical. Measured: that spelling passes the earlier guard, is
    verdict-identical to this one over all 66,430 values the case above
    enumerates — zero disagreements — and costs 93,329 us at 4,090 spaces against
    131 us for the shipped form, which is the same quadratic curve the deleted
    `\\s*` produced. Requiring the segment between `[:=]` and the trailing value
    class to equal the run and the lookahead EXACTLY reds an insertion on either
    side. It still would not catch an overlap spelled without a whitespace
    quantifier at all, which is the proxy's remaining limit.

    MUTATION EVIDENCE. Both insertions red this case and nothing else:
    `[:=]\\s*(?:<…>|\\s)*(?!<…>)` and `[:=](?:<…>|\\s)*\\s*(?!<…>)`.
    """
    pattern = dict(K._FORBIDDEN)["token-credential"].pattern
    value_class = r"[^\s]"
    expected_segment = r"(?:<[a-z][a-z0-9-]*>|\s)*(?!<[a-z][a-z0-9-]*>)"
    _head, separator, tail = pattern.partition("[:=]")
    assert separator, (
        "the leg no longer spells its separator `[:=]`, so this guard cannot "
        "locate the segment it bounds: %r" % pattern
    )
    assert tail.endswith(value_class), (
        "the leg no longer ends in the `[^\\s]` value class, so this guard "
        "cannot locate the segment it bounds: %r" % pattern
    )
    assert tail[: -len(value_class)] == expected_segment, (
        "the segment between the separator and the value class is no longer "
        "exactly the placeholder-and-whitespace run followed by its lookahead. "
        "A whitespace quantifier on EITHER side of that run overlaps the run's "
        "own `\\s` branch, and the two overlapping quantifiers cost quadratic "
        "time on a line carrying only whitespace after the separator — 93,329 us "
        "at 4,090 spaces against 131 us — with no verdict changed anywhere, so "
        "nothing but this assertion can catch it: %r" % pattern
    )


#: The two lengths the cost is measured at. 4,090 spaces is what fills
#: `MAX_LINE_BYTES` after the `token=` head, so it is the worst line the
#: transformer can hand this leg; 200 is the short reference the module's own
#: comment records beside it.
_COST_SHORT_SPACES = 200
_COST_LONG_SPACES = 4090


def _token_leg_search_cost(spaces: int, repeats: int) -> float:
    """Seconds per `search` on the leg's FAILURE path, as a minimum of five.

    The minimum rather than the mean: a scheduler steals time and never gives
    it back, so the smallest observation is the one least contaminated by the
    machine. The loop is repeated inside each sample so one sample is
    milliseconds rather than microseconds, which keeps the clock's resolution
    out of the ratio.
    """
    leg = dict(K._FORBIDDEN)["token-credential"]
    line = "token=" + " " * spaces
    assert leg.search(line) is None, "the probe must take the FAILURE path"
    best = None
    for _sample in range(5):
        started = time.perf_counter()
        for _attempt in range(repeats):
            leg.search(line)
        elapsed = (time.perf_counter() - started) / repeats
        best = elapsed if best is None else min(best, elapsed)
    return best


def test_the_token_leg_failure_path_cost_does_not_grow_superlinearly():
    r"""#820. The MEASURED half of the linear-cost property, beside the
    structural proxy that pins the pattern's shape.

    The structural guard above asserts the one shape that produces the cost; it
    cannot observe the cost itself, and it admits by its own account an overlap
    spelled without a whitespace quantifier at all. This case observes the cost
    directly, over the same two lengths the module's comment records.

    WHY THIS IS NOT THE WALL-CLOCK CEILING THAT CASE DECLINED TO WRITE. A
    ceiling such as `elapsed < 6.237` fails on a loaded runner and passes on an
    idle one, whichever way the mechanism behaves, which is the class of
    assertion the suite does not write. What is asserted here
    is a RATIO between two measurements taken back to back on the same machine,
    against a bound derived from the length ratio rather than from a duration.
    Load that doubles the machine's cost doubles both terms and moves the ratio
    not at all, and no literal ever bounds a measured duration from above.

    THE NUMBERS THE BOUND SITS BETWEEN, both from the module's own record.
    Linear: 6.7 us at 200 spaces and 119 us at 4,090, a ratio of about 18,
    against a length ratio of 20.45. Quadratic, which is what the deleted
    redundant `\s*` cost: 131 us and 93,329 us, a ratio of about 712. The bound
    is 120 — about seven times the linear ratio and about six times below the
    quadratic one — so it separates the two curves with room on both sides
    rather than pinning a machine's speed.
    """
    short = _token_leg_search_cost(_COST_SHORT_SPACES, 400)
    long_line = _token_leg_search_cost(_COST_LONG_SPACES, 20)
    # Non-vacuity: a zero reading would make the ratio meaningless.
    assert short > 0.0 and long_line > 0.0, (short, long_line)
    length_ratio = _COST_LONG_SPACES / _COST_SHORT_SPACES
    assert long_line < short * 120, (
        "the leg's failure-path cost grew %.1f times over a %.1f times longer "
        "line, which is the quadratic curve a whitespace quantifier standing "
        "beside the run's own `\\s` branch produces. Measured %.1f us at %d "
        "spaces and %.1f us at %d."
        % (long_line / short, length_ratio,
           short * 1e6, _COST_SHORT_SPACES,
           long_line * 1e6, _COST_LONG_SPACES)
    )


@pytest.mark.parametrize("word", TOKEN_CREDENTIAL_WORDS)
def test_the_validator_catches_a_transformer_regression_independently(word):
    """#812, extended to all five spellings by #820. This is the property the
    module's disjointness comment protects, and the only test that actually
    demonstrates it: with the transformer's token pattern disabled, the
    validator must still refuse the credential.

    A regex that merely restates the transformer's would pass the static
    reachability check while sharing its blind spots. Mutating the transformer
    and requiring the validator to hold is what distinguishes the two.

    PARAMETERIZED OVER EVERY SPELLING, because one entry now carries five of
    them and the mutation removes the entry whole. A spelling the transformer
    reduces and this leg cannot see would leak the moment the entry regressed,
    and a single `token` row could not tell: the bare word passed here
    throughout the two years the four prefixed spellings matched neither
    surface.

    The carrier's value is twenty DIGITS rather than a hex string, and the
    spelling's own words are registered in this context only. Both choices
    exist so that the leak is actually reachable and the refusal is actually
    the new leg's: a hex value long enough to reach `_FORBIDDEN`'s `long-hex`
    leg would be refused without the new leg and prove nothing, a shorter hex
    value carries a word the ordinary-word check refuses so the whole-line
    fallback would mask the leak instead of publishing it, and digits carry no
    word at all.
    """
    original = K._TYPED_PATTERNS
    mutated = tuple(
        entry for entry in original
        if entry[0].pattern != TRANSFORMER_TOKEN_ENTRY_PATTERN
    )
    assert len(mutated) == len(original) - 1, "the mutation removed nothing"
    ctx = _ctx(known_tokens=KNOWN_TOKENS | _PREFIX_VOCABULARY)
    try:
        K._TYPED_PATTERNS = mutated
        leaked = K.scrub_line(f"{word}={_TOKEN_SECRET}", ctx)
        assert _TOKEN_SECRET in leaked, (
            "the mutation did not actually leak, so this proves nothing: %r"
            % leaked
        )
        assert K.validate_export([leaked]), (
            "the validator did not independently refuse a leaked credential: "
            "%r" % leaked
        )
    finally:
        K._TYPED_PATTERNS = original


# ------------------------------------- #769 S7: the token leg degrades per line
#
# #812 gave `token-credential` a value class that no longer refuses the
# transformer's own placeholders, and #769 S7 then moved the reason into
# `PER_LINE_VIOLATION_REASONS` and moved the leg to the END of `_FORBIDDEN`. The
# two cases below guard the two things that pair makes fragile: the degradation
# itself, and the ordering the degradation depends on.


def test_the_token_credential_leg_degrades_per_line():
    """#769 S7. A token-credential violation costs its line, not the export.

    The leg's primary designed firing class is a value whose head a root or a
    typed substitution consumed, leaving a raw tail, and the transformer produces
    that with nothing regressed in either surface. So its firing is not evidence
    that the UNFLAGGED lines cannot be trusted, which is the only protection a
    wholesale refusal adds. This case pins what the per-line filing buys the
    operator: the flagged line's bytes still never reach the output, and every
    other byte of the failure extract still does.

    The replacement text and the notice are asserted literally because
    `apply_validation_redactions` puts both back through the same validator, and
    a reason string that did not clear it would escalate to
    `unvalidatable-replacement` and withhold the export after all. The word
    `token` in `token-credential` is followed by `-` rather than by `:` or `=`,
    so this leg does not match its own replacement text.

    MUTATION EVIDENCE. Removing `"token-credential"` from
    `PER_LINE_VIOLATION_REASONS` reds this case: `record["refused"]` becomes
    True, `record["refusal"]` becomes `token-credential`, the notice stays None
    and the flagged line keeps its bytes.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    leak = K.scrub_line("token=/repo90210904812340981234", ctx)
    assert leak == "token=<repo>90210904812340981234", leak
    corpus = [
        "FAIL: <path> golden diverged",
        leak,
        "1 failed, 100 passed in 45.67s",
    ]
    violations = K.validate_export(corpus, roots=ctx.roots)
    assert [v["reason"] for v in violations] == ["token-credential"], violations
    lines, record = K.apply_validation_redactions(
        corpus, violations, roots=ctx.roots)
    assert record["refused"] is False, record
    assert record["refusal"] is None, record
    assert lines[1] == (
        "[REDACTED: line refused by the validator: token-credential]"
    ), lines[1]
    assert record["notice"] == (
        "[REDACTED: 1 of 3 lines were refused by the validator and replaced; "
        "reasons: token-credential]"
    ), record["notice"]
    assert lines[0] == corpus[0], lines[0]
    assert lines[2] == corpus[2], lines[2]
    assert not any(
        "90210904812340981234" in text for text in lines + [record["notice"]]
    ), lines


# A line violating `token-credential` AND a leg that may not degrade.
# `validate_export` reports the FIRST leg that matches, and `token-credential`
# is the only reason in `_FORBIDDEN` that `PER_LINE_VIOLATION_REASONS` contains,
# so the token leg's position in the tuple decides whether the other leg's
# refusal survives. The control byte is built with `chr` so this file stays
# ASCII.
SHADOWED_WHOLESALE_LINES = (
    ("token: value" + chr(1) + "payload", "control-bytes"),
    ("token=/etc/passwd", "absolute-path"),
)


@pytest.mark.parametrize(
    "line,expected", SHADOWED_WHOLESALE_LINES,
    ids=("control-bytes", "absolute-path"),
)
def test_a_wholesale_leg_is_not_shadowed_by_the_token_leg(line, expected):
    """#769 S7. A wholesale leg still refuses when a token credential shares
    its line.

    With the token entry at its former position between `credential` and
    `credential-url`, both of these lines reported `token-credential`. Two
    reviews called that a diagnosis-quality defect with no effect on safety, and
    that was correct only while the leg refused wholesale, because both reasons
    withheld the export either way. Once `token-credential` degrades per line,
    the misreport downgrades the other leg's refusal: a control-byte disclosure
    or an unsubstituted absolute path sharing a line with `token:` would be
    replaced per line and the export would publish.

    Both halves are asserted, because the reported reason alone does not prove
    the outcome and the outcome alone does not prove which leg produced it.

    MUTATION EVIDENCE. Moving the `token-credential` entry back between
    `credential` and `credential-url` reds both parameters: the reported reason
    becomes `token-credential` and `record["refused"]` becomes False.
    """
    reasons = [v["reason"] for v in K.validate_export([line])]
    assert reasons == [expected], (line, reasons)
    violations = K.validate_export([line])
    _lines, record = K.apply_validation_redactions([line], violations)
    assert record["refused"] is True, record
    assert record["refusal"] == expected, record
    assert record["notice"] is None, record


def test_every_wholesale_denylist_leg_precedes_every_per_line_leg():
    """#769 S7. The positional requirement `PER_LINE_VIOLATION_REASONS` puts on
    `_FORBIDDEN`, stated over the tuple itself rather than over two example
    lines.

    `validate_export` reports the first leg that matches, so a leg whose reason
    degrades per line must be matched after every leg whose reason does not.
    Otherwise a line violating both is replaced per line and the wholesale leg's
    refusal is downgraded. The behavioural case above covers the two shapes
    measured on the shipped kernel; this one covers a leg added later, which no
    example line can reach.

    The two vacuity guards are assertions rather than skips on purpose, so
    unfiling `token-credential` from `PER_LINE_VIOLATION_REASONS` reds this case
    instead of emptying it. Measured: that mutation reds this case on the
    per-line guard and reds
    `test_the_token_credential_leg_degrades_per_line` on the refusal outcome.
    """
    names = [name for name, _pattern in K._FORBIDDEN]
    per_line = [
        i for i, name in enumerate(names)
        if name in K.PER_LINE_VIOLATION_REASONS
    ]
    wholesale = [
        i for i, name in enumerate(names)
        if name not in K.PER_LINE_VIOLATION_REASONS
    ]
    assert per_line, "no denylist leg degrades per line, so this case is vacuous"
    assert wholesale, (
        "no denylist leg refuses wholesale, so this case is vacuous"
    )
    assert min(per_line) > max(wholesale), (
        "a per-line denylist leg is matched before a wholesale one and can "
        "shadow its refusal: %r" % (names,)
    )


# ---------------------------- #769 S7: the transformer-health canary
#
# The escalation `token-credential`'s mixed firing classes needed. Filing the
# reason in `PER_LINE_VIOLATION_REASONS` is right for the kind of firing that
# happens with the transformer working as shipped, and it removes the incidental
# protection a wholesale filing gave the kind that happens when the transformer
# has regressed. A canary run once per publication separates the two: a healthy
# transformer with an over-broad validator hit costs one line, and a regressed
# one withholds every line including the residuals no leg can see.
#
# The canary literal is restated here rather than read from the kernel alone,
# because a case that reads the kernel's constant would pass for any literal the
# kernel happened to carry, and a literal another typed pattern claims would make
# the whole check vacuous.
DECLARED_TRANSFORMER_CANARY = "token=cctally-transformer-health-canary"


def _without_the_token_entry(monkeypatch):
    """`_TYPED_PATTERNS` with the transformer's token entry deleted.

    The same mutation `test_the_validator_catches_a_transformer_regression_
    independently` performs, which is the mutation the review built its
    counter-example with.
    """
    original = K._TYPED_PATTERNS
    mutated = tuple(
        entry for entry in original
        if entry[0].pattern != TRANSFORMER_TOKEN_ENTRY_PATTERN
    )
    assert len(mutated) == len(original) - 1, "the mutation removed nothing"
    monkeypatch.setattr(K, "_TYPED_PATTERNS", mutated)


def test_the_canary_is_claimed_only_by_the_token_entry():
    """#769 S7. The canary's verdict depends on the token entry and nothing else.

    A probe another typed pattern also claims would keep passing with the token
    entry gone, and the check would then report health it had not measured. Three
    things are asserted, because none of them implies the others: the literal is
    the one this file declares, exactly one entry in `_TYPED_PATTERNS` matches it
    and that entry is the token one, and deleting that entry leaves the line byte
    for byte with no decided span.

    MUTATION EVIDENCE, and the two mutations differ in how dangerous they are.
    Respelling the kernel's literal as `bearer=cctally-transformer-health-canary`
    makes the `bearer` entry claim the WHOLE line, so with the transformer's token
    entry deleted the reduction is still `<credential>` over a decided span, the
    canary reports health it has not measured, and the export publishes
    `token=<repo><a90210904812340981234>` with the twenty digits intact. Measured:
    that mutation reds this case on the declared-literal and single-claimant
    assertions and reds the two regression cases below with it. Respelling it as
    `token=sk-canaryvalue123` is the quieter half: the `sk-` entry can claim the
    value too, so the claim this case makes is no longer true, and measurement
    shows this case is the ONLY one that reds — every behavioural case stays green
    because the token entry still matches first. A literal that no entry reduces
    at all, `token=canary@example.invalid`, reds 33 cases including this one,
    because the canary then fails on a healthy kernel.

    EVERY COUNT IN THIS SECTION IS PYTEST NODES OVER THIS WHOLE MODULE, whose 488
    nodes all pass unmutated, so each one reproduces as `bin/cctally-test-remote
    python3 -m pytest tests/test_test_evidence_kernel.py -q` with that one edit
    applied to `bin/_lib_test_evidence.py`. The first two figures are the same
    under any narrower scope, because both mutations red only cases in this
    section. The third is not: an earlier form of this paragraph counted it over
    this section plus `test_the_token_credential_leg_degrades_per_line` and
    `test_no_violations_leaves_the_extract_and_the_record_untouched` and gave it
    as ten, which is what that subset measures and not what the command above
    prints. The whole module is the scope stated here because it is the scope one
    command reproduces.
    """
    assert K.TRANSFORMER_CANARY_LINE == DECLARED_TRANSFORMER_CANARY, (
        "the kernel's canary literal is no longer the one this file declares, "
        "so nothing here has checked that the new literal is unconfusable: %r"
        % K.TRANSFORMER_CANARY_LINE
    )
    claimants = [
        (pattern.pattern, token)
        for pattern, token in K._TYPED_PATTERNS
        if pattern.search(DECLARED_TRANSFORMER_CANARY)
    ]
    assert claimants == [
        (TRANSFORMER_TOKEN_ENTRY_PATTERN, "<credential>")
    ], claimants
    # The canary is also reachable by neither path rule and by no root, so the
    # empty context the check uses cannot consume it either.
    assert K._PATH_SCAN_RE.search(DECLARED_TRANSFORMER_CANARY) is None


def test_the_healthy_kernel_passes_the_transformer_canary():
    """#769 S7. The reduction, measured rather than assumed.

    The exact `<credential>` replacement AND the decided span, because the span
    is what the check reads: a reduction that produced the right text without
    marking it decided would mean the transformer had stopped reporting where it
    acted, and `unknown_vocabulary` reads those same spans.
    """
    reduced, spans = K._reduce(K.TRANSFORMER_CANARY_LINE, K.ScrubContext())
    assert reduced == K.TRANSFORMER_CANARY_EXPECTED, reduced
    assert spans == ((0, len(K.TRANSFORMER_CANARY_EXPECTED)),), spans
    assert K._transformer_health_ok() is True


# The audit hook behind the no-I/O half of the case below, and every property
# that keeps installing one inside a test suite safe.
#
# AN AUDIT HOOK CANNOT BE REMOVED ONCE INSTALLED. This one is therefore
# installed at most once per process and is INERT outside a probe window:
# `_AUDIT_WINDOW` is empty for the whole of the rest of the suite, which is the
# only state the other cases in this module — and the other modules that share
# an xdist worker with it — ever observe. The hook also never raises, because an
# exception raised inside a hook surfaces in whatever unrelated code happened to
# emit the event rather than here.
#
# THE THREAD FILTER IS PART OF THAT ISOLATION rather than a refinement of it. A
# pytest-xdist worker keeps a receiver thread doing socket reads, so a hook that
# recorded every thread's events would capture `socket.*` from that thread
# inside the window and red the case intermittently.
_AUDIT_WINDOW = []
_AUDIT_HOOK_INSTALLED = []


def _audit_probe(event, args):
    """Record one audit event when a window is open on this thread."""
    window = _AUDIT_WINDOW
    if window and window[0][0] == threading.get_ident():
        window[0][1].append(event)


@contextlib.contextmanager
def _recorded_audit_events():
    """Every audit event THIS thread emits inside the block."""
    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_audit_probe)
        _AUDIT_HOOK_INSTALLED.append(True)
    events = []
    _AUDIT_WINDOW.append((threading.get_ident(), events))
    try:
        yield events
    finally:
        _AUDIT_WINDOW.clear()


def test_the_canary_needs_no_repository_and_no_subprocess(monkeypatch):
    """#769 S7. Data-independent, in-memory and constant.

    It runs once per publication, so a probe that read the repository would add a
    `git ls-files` per publication: that is what `build_known_tokens` does, and
    borrowing the caller's real context is the obvious edit somebody will try.
    The context the check builds carries no roots and no predicates, so no
    caller's data can change its verdict either.

    Two claims, because neither implies the other. NO I/O AT ALL: an audit hook
    records every event the call emits on this thread, and no `open`, `os.*`,
    `subprocess.*` or `socket.*` event is among them. AN EMPTY CONTEXT: every
    `ScrubContext` the call builds, and the one the reduction actually receives,
    carries no roots, no path predicate, no vocabulary and no case ids.

    THE I/O CLAIM IS MEASURED RATHER THAN INFERRED FROM AN IMPORT. An earlier
    form asserted `not hasattr(K, "subprocess")`, which established neither half
    of what its message said: the kernel imports `os`, so `os.popen` and
    `os.system` were reachable from it for as long as that assertion stood, and a
    file read was not covered at all.
    `test_the_public_kernel_imports_only_the_standard_library` already enumerates
    every module the published kernel may import, which is the stronger form of
    the claim that assertion was reaching for.

    THE CONTEXT'S STATE IS ASSERTED, NOT THE SYNTAX THAT PRODUCED IT. An earlier
    form parsed the kernel and required the function's single `ScrubContext(...)`
    call to be argument-free, which pinned WHERE the context is built as well as
    THAT it is empty. Hoisting an empty context to a module constant is an
    ordinary optimization that weakens nothing, and it red that assertion with an
    `ast.dump` of the call and red the behavioural assertion beside it.

    MUTATION EVIDENCE, all counted as pytest nodes over this whole module.
    Building the context as `ScrubContext(known_tokens=())` reds this case and
    nothing else, which is exactly why the case is here: an argument threaded in
    changes no verdict today, so no behavioural case can see it. Making the
    canary read a file — `open(__file__, "rb").close()` ahead of the reduction —
    reds this case and nothing else as well. Hoisting the construction to a
    module-level `ScrubContext()` and passing that constant reds NOTHING, which
    is the whole point of asserting state rather than syntax.
    """
    with _recorded_audit_events() as events:
        assert K._transformer_health_ok() is True
    reached = sorted({
        event for event in events
        if event == "open"
        or event.startswith(("os.", "subprocess.", "socket."))
    })
    assert reached == [], reached
    # NON-VACUITY FOR AN ABSENCE. The list above would also be empty if the hook
    # recorded nothing at all, so one deliberate file read inside a second window
    # establishes that the hook is live and that `open` is a name it records.
    with _recorded_audit_events() as control:
        with open(REPO / "bin" / "_lib_test_evidence.py", "rb") as handle:
            handle.read(1)
    assert "open" in control, control

    observed = []
    real_context = K.ScrubContext
    real_reduce = K._reduce

    def _record_context(*args, **kwargs):
        context = real_context(*args, **kwargs)
        observed.append(context)
        return context

    def _record_reduce(text, context):
        observed.append(context)
        return real_reduce(text, context)

    monkeypatch.setattr(K, "ScrubContext", _record_context)
    monkeypatch.setattr(K, "_reduce", _record_reduce)
    assert K._transformer_health_ok() is True
    # The reduction is reached on every path this check has, so this is a
    # non-vacuity guard rather than a claim of its own.
    assert observed, "no ScrubContext reached the reduction"
    for context in observed:
        assert context.roots == {}, context.roots
        assert context.is_public_path is None, context.is_public_path
        assert context.known_tokens is None, context.known_tokens


def test_the_canary_reason_is_outside_the_per_line_set():
    """#769 S7. The refusal reason names no line and replaces none.

    It is not a leg's verdict, so it is not a member of the per-line set and it
    is not a name in `_FORBIDDEN` either. Filing it per line would restore
    exactly the publication this check exists to stop.
    """
    assert K.TRANSFORMER_HEALTH_REFUSAL not in K.PER_LINE_VIOLATION_REASONS
    assert K.TRANSFORMER_HEALTH_REFUSAL not in {
        name for name, _pattern in K._FORBIDDEN
    }
    # It states what happened rather than naming a leg, which is what lets an
    # operator reading the sidecar look at the transformer instead of hunting
    # for a credential in the export.
    assert K.TRANSFORMER_HEALTH_REFUSAL == "transformer-health-check-failed"
    # MUTATION EVIDENCE. Adding the reason to `PER_LINE_VIOLATION_REASONS` reds
    # this case and nothing else, because the canary path does not consult the
    # set: the filing would be wrong without changing a verdict.


def test_the_healthy_canary_leaves_the_four_leak_rows_costing_one_line_each():
    """#769 S7. Per-line behaviour is unchanged when the transformer is healthy.

    The four rows of `TOKEN_SECRET_BEHIND_A_PLACEHOLDER` are the leg's designed
    firing class: the transformer is working exactly as shipped, a substitution
    consumed the value's head, and a raw tail survived. All four are put in ONE
    corpus here, which the per-row cases above do not do, because what the
    unconditional canary could have broken is precisely the publication: a check
    that refused on healthy output would cost the operator the whole extract on
    the commonest firing this leg has.

    MUTATION EVIDENCE. Changing `TRANSFORMER_CANARY_EXPECTED` to `<credentials>`
    makes the canary fail on a healthy kernel, and it then reds 32 of this
    module's 488 pytest nodes, this one among them — every refusal path, the
    pre-existing per-line degradation case and the clean-record case included.
    That breadth is the hazard this case guards: an over-strict canary withholds
    every export. The figure is counted over the whole module, on the scope and
    with the command `test_the_canary_is_claimed_only_by_the_token_entry` states;
    an earlier form gave it as nine, which is what this section plus those two
    named cases measures rather than what the module does.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token"})
    published = []
    for raw, expected in TOKEN_SECRET_BEHIND_A_PLACEHOLDER:
        line = K.scrub_line(raw, ctx)
        assert line == expected, (raw, line)
        assert "90210904812340981234" in line, line
        published.append(line)
    corpus = [GOOD_EXTRACT_LINE] + published + [GOOD_EXTRACT_LINE]
    violations = K.validate_export(corpus, roots=ctx.roots)
    assert [v["reason"] for v in violations] == ["token-credential"] * 4, (
        violations
    )
    lines, record = K.apply_validation_redactions(
        corpus, violations, roots=ctx.roots)
    assert record["refused"] is False, record
    assert record["refusal"] is None, record
    assert lines.count(
        "[REDACTED: line refused by the validator: token-credential]"
    ) == 4, lines
    assert lines.count(GOOD_EXTRACT_LINE) == 2, lines
    assert record["notice"] and "4 of 6" in record["notice"], record
    assert not any(
        "90210904812340981234" in text for text in lines + [record["notice"]]
    ), lines


# The review's counter-example, stated as data. The first row is what the
# validator's own leg catches; the second is the residual it admits, because the
# secret's own bytes are placeholder-shaped. With `token-credential` filed per
# line and no health check, the first row cost one replaced line and the second
# PUBLISHED with the twenty digits intact.
# `(raw, published, carries the secret)` under a transformer whose token entry
# has been deleted. The FIRST row leaks and the validator flags it; the SECOND
# carries no secret and the validator admits it, which is why a per-line remedy
# alone would have written the export with the first row replaced and the second
# published, and why the canary has to withhold both.
#
# THE SECOND ROW USED TO BE A LEAK AND IS NOT ANY MORE (#821). It was
# `token=/repo<a90210904812340981234>`, which the regressed transformer
# published as `token=<repo><a90210904812340981234>` with its twenty digits
# intact and no leg refused. The provenance check closed that at the source: the
# tail is a placeholder-shaped span `_reduce` did not write, so the line now
# fails closed whether or not the token entry is present. What the row must
# still supply is a line a REGRESSED transformer publishes and the validator
# does not flag, and `token=user@example.com` is one: the email substitution
# DECIDES the value's span, so the provenance check is satisfied and the
# ordinary-word check publishes `token=<email>`, which the validator admits
# because `email` is a name the transformer really writes. A healthy transformer
# reduces the whole line to `<credential>` instead.
#
# THE RAW INPUT MATTERS, and `token=<email>` typed literally is NOT this row.
# That span is bytes a caller supplied rather than bytes `_reduce` wrote, so the
# provenance check fails closed on it — which is the whole content of #821 and
# is asserted in its own case.
REGRESSED_TRANSFORMER_CORPUS = (
    ("token=90210904812340981234", "token=90210904812340981234", True),
    ("token=user@example.com", "token=<email>", False),
)
REGRESSED_TRANSFORMER_SECRET = "90210904812340981234"


def test_a_regressed_transformer_refuses_the_export_and_the_residual_secret(
    monkeypatch,
):
    """#769 S7. The counter-example the review measured, now refused wholesale.

    Both halves are asserted, because neither proves the other. The transformer
    really publishes the first row with the twenty digits in it, and the
    validator really finds only ONE violation over the two rows — so per-line
    filing alone would have replaced the first row and written the second. The
    canary is what withholds both.

    THE SECOND ROW CHANGED IN #821, and the corpus records why: it used to be a
    leak the validator admitted, and the transformer's provenance check now
    fails closed on it whether or not the token entry is present. The property
    this case pins is unchanged — a regressed transformer produces an export in
    which some lines are unflagged, and the canary withholds those too.

    The assertion is the ABSENCE OF THE SECRET from everything the function
    returns, not merely `refused is True`. A caller that read the lines without
    reading the record is the failure mode a refusal has to survive, and every
    refusal path returns no lines for that reason.

    MUTATION EVIDENCE. Deleting the `_transformer_health_ok` call from
    `apply_validation_redactions` reds this case: `record["refused"]` becomes
    False, one line is replaced, and the returned lines carry
    `token=<repo><a90210904812340981234>`.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token", "a"})
    _without_the_token_entry(monkeypatch)
    corpus = []
    for raw, expected, carries_secret in REGRESSED_TRANSFORMER_CORPUS:
        line = K.scrub_line(raw, ctx)
        assert line == expected, (raw, line)
        assert (REGRESSED_TRANSFORMER_SECRET in line) is carries_secret, line
        corpus.append(line)
    violations = K.validate_export(corpus, roots=ctx.roots)
    # Non-vacuity for the whole case: the validator sees the first row and
    # admits the second, which is why a per-line remedy would have published it.
    assert [v["reason"] for v in violations] == ["token-credential"], violations
    assert [v["index"] for v in violations] == [0], violations
    lines, record = K.apply_validation_redactions(
        corpus, violations, roots=ctx.roots)
    assert record["refused"] is True, record
    assert record["refusal"] == K.TRANSFORMER_HEALTH_REFUSAL, record
    assert lines == [], lines
    assert record["notice"] is None, record
    assert REGRESSED_TRANSFORMER_SECRET not in json.dumps(
        [lines, record], default=repr
    ), (lines, record)


def test_the_canary_runs_even_when_the_validator_found_nothing(monkeypatch):
    """#769 S7. The unconditional run, which is the whole of what it buys.

    A probe gated on `token-credential` firing would never be consulted on this
    corpus, because a regressed transformer produces lines no leg refuses. Such
    an export publishes with the check never reached, so running the canary once
    per publication regardless of what the validator found is the property, not
    an incidental simplification.

    THE CORPUS CHANGED IN #821, and the reason is recorded rather than left to
    be rediscovered. This case used to reach the unflagged state through a
    SECRET of the placeholder-shaped residual class —
    `token=/repo<a90210904812340981234>` published with its twenty digits and
    refused by nothing. The transformer's provenance check closed that class, so
    the state is now reached through a line that carries no secret at all: a
    healthy transformer reduces `token=user@example.com` to `<credential>`, and
    a regressed one publishes `token=<email>` over the email substitution's own
    decided span. The canary's property does not depend on a secret being
    present, only on the validator having found nothing.

    MUTATION EVIDENCE. Gating the call on
    `any(v.get("reason") == "token-credential" for v in violations)` reds this
    case and the six rows of `test_a_canary_that_cannot_be_evaluated_refuses`,
    which pass no violation either, and leaves
    `test_a_regressed_transformer_refuses_the_export_and_the_residual_secret`
    green, because a `token-credential` violation IS present there. Moving the
    call below the `if not violations` return reds exactly the same seven.
    """
    ctx = _ctx(known_tokens=KNOWN_TOKENS | {"token", "a"})
    _without_the_token_entry(monkeypatch)
    # A line only a HEALTHY transformer reduces to `<credential>`, published by
    # the regressed one with the email substitution's DECIDED placeholder where
    # the value was, and admitted by every leg — so nothing the validator
    # reports could gate the canary on this corpus.
    unreduced = K.scrub_line("token=user@example.com", ctx)
    assert unreduced == "token=<email>", unreduced
    corpus = [GOOD_EXTRACT_LINE, unreduced, GOOD_EXTRACT_LINE]
    violations = K.validate_export(corpus, roots=ctx.roots)
    # Non-vacuity: nothing was flagged, so no violation-gated check could fire.
    assert violations == [], violations
    lines, record = K.apply_validation_redactions(
        corpus, violations, roots=ctx.roots)
    assert record["refused"] is True, record
    assert record["refusal"] == K.TRANSFORMER_HEALTH_REFUSAL, record
    assert record["reasons"] == [], record
    assert record["redacted"] == 0, record
    assert record["total"] == 3, record
    assert lines == [], lines
    assert REGRESSED_TRANSFORMER_SECRET not in json.dumps(
        [lines, record], default=repr
    ), (lines, record)


# Every way the canary can fail to produce an answer. An unevaluable canary is
# an unhealthy transformer, not an inconclusive probe: treating "I could not
# tell" as "healthy" would publish on exactly the faults the check exists to
# catch.
UNEVALUABLE_CANARY_REDUCERS = {
    "raises": lambda text, ctx: (_ for _ in ()).throw(RuntimeError("boom")),
    # The span is the EXPECTED one and only the text is wrong, so this row
    # isolates the text conjunct. A row whose span is also wrong is caught by
    # the span conjunct and proves nothing about the text one.
    "wrong-text": lambda text, ctx: ("token=<cred>", ((0, 12),)),
    "no-decided-span": lambda text, ctx: ("<credential>", ()),
    "extra-decided-span": lambda text, ctx: ("<credential>", ((0, 6), (6, 12))),
    "unpackable-into-nothing": lambda text, ctx: None,
    "wrong-arity": lambda text, ctx: ("<credential>", ((0, 12),), "extra"),
}


@pytest.mark.parametrize("mode", sorted(UNEVALUABLE_CANARY_REDUCERS))
def test_a_canary_that_cannot_be_evaluated_refuses(mode, monkeypatch):
    """#769 S7. Fail closed on the check itself.

    Six failure modes, because the reduction can fail to answer in more ways than
    by raising: a wrong replacement, a replacement that reports no decided span,
    one that reports the span in pieces, and a return value that cannot be
    unpacked at all or unpacks to the wrong arity. Every one of them refuses.

    MUTATION EVIDENCE, measured row by row. Narrowing the clause to
    `except re.error` reds the three rows that raise — `raises`,
    `unpackable-into-nothing` and `wrong-arity` — as FAILURES, because an
    exception raised in a test body is a pytest failure and not an error; the
    module reports `3 failed, 485 passed` and no error at all under that
    mutation. Returning True from the `except` clause reds those same three and
    NOT the other three, because a wrong answer is not an exception. Dropping the
    `tuple(spans) == …` conjunct reds `no-decided-span` and
    `extra-decided-span`; dropping the `reduced == TRANSFORMER_CANARY_EXPECTED`
    conjunct reds `wrong-text`, whose span is deliberately the expected one so
    that it isolates the text conjunct. Deleting the whole check reds all six.
    """
    monkeypatch.setattr(K, "_reduce", UNEVALUABLE_CANARY_REDUCERS[mode])
    assert K._transformer_health_ok() is False
    lines, record = K.apply_validation_redactions(
        [GOOD_EXTRACT_LINE] * 3, [], ROOTS)
    assert record["refused"] is True, record
    assert record["refusal"] == K.TRANSFORMER_HEALTH_REFUSAL, record
    assert lines == [], lines


def test_the_canary_does_not_swallow_an_operator_interrupt(monkeypatch):
    """#769 S7. `SystemExit` and `KeyboardInterrupt` stay outside the clause.

    Neither is a failure mode of a pure in-memory reduction, and swallowing an
    operator's interrupt in order to record a canary verdict would be a worse
    outcome than refusing. The clause is `except Exception` for that reason, and
    this case is what stops it being widened to `BaseException`.
    """
    def _interrupt(text, ctx):
        raise KeyboardInterrupt

    monkeypatch.setattr(K, "_reduce", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        K._transformer_health_ok()


# Every refusal path reachable without a mutation, with the input that reaches
# it. The canary path is checked first and has its own cases above; these three
# are reached only once it has passed. `unvalidatable-replacement` is the fourth
# and is unreachable from real data, so it has its own case below.
REFUSAL_PATHS = (
    ("email", ["maintainer@example.invalid"], [
        {"index": 0, "reason": "email"}]),
    ("unlocatable-violation", [GOOD_EXTRACT_LINE], [
        {"index": 99, "reason": "unknown-counter-word"}]),
    ("unclassified-violation", [GOOD_EXTRACT_LINE], [{"index": 0}]),
)


@pytest.mark.parametrize(
    "expected,lines,violations", REFUSAL_PATHS,
    ids=[row[0] for row in REFUSAL_PATHS],
)
def test_every_refusal_path_returns_no_lines(expected, lines, violations):
    """#769 S7. "Publish nothing" is a property of the value, not only a rule.

    Each refusal path used to return the caller's own list, which was safe by
    convention: both callers read `refused` before they read the lines. A
    refusal is exactly the occasion on which a caller that skipped the
    convention would write out unsanitized text, so every path now returns an
    empty list and `total` carries the count that was withheld.

    MUTATION EVIDENCE. Restoring `return lines, record` on the content branch
    reds the `email` and `unclassified-violation` rows, which is both of the rows
    that reach it; restoring it on the unlocatable branch reds the
    `unlocatable-violation` row; restoring it on the re-validation branch reds
    `test_the_unvalidatable_replacement_path_returns_no_lines_either`; and
    restoring it on the canary path reds
    `test_a_regressed_transformer_refuses_the_export_and_the_residual_secret`
    together with the six unevaluable rows.
    """
    out, record = K.apply_validation_redactions(lines, violations, ROOTS)
    assert record["refused"] is True, record
    assert record["refusal"] == expected, record
    assert out == [], out
    assert record["total"] == len(lines), record


def test_the_unvalidatable_replacement_path_returns_no_lines_either(monkeypatch):
    """#769 S7. The fourth refusal path, which no real reason can reach.

    Every reason the kernel writes into a placeholder clears the validator —
    `test_every_redaction_placeholder_clears_the_validator` measures that over
    the whole vocabulary — so this path is reachable only by making the re-check
    refuse. The canary is untouched by the mutation, because it reads `_reduce`
    rather than `validate_export`.
    """
    monkeypatch.setattr(
        K, "validate_export",
        lambda lines, roots=None: [
            {"index": 0, "reason": "email", "excerpt": ""}],
    )
    out, record = K.apply_validation_redactions(
        [BAD_EXTRACT_LINE],
        [{"index": 0, "reason": "unknown-counter-word"}],
        ROOTS,
    )
    assert record["refused"] is True, record
    assert record["refusal"] == "unvalidatable-replacement", record
    assert out == [], out


# ------------------------------------------ the private failure detail (#1011)
#
# The console block and the public extract are scrubbed; the private detail is
# the same failure, unscrubbed and bounded, kept only on the runner. These cases
# pin the parser against pinned-pytest output, the tail-first byte bounds and
# the shares between subjects. None of them asserts anything about the scrub.

import os as _os  # noqa: E402  (appended section; the head of the file is frozen)
import subprocess as _subprocess  # noqa: E402

_DETAIL_REAP_MESSAGE = "the reap deadline passed before the group exited"
_DETAIL_SECOND_MESSAGE = "second genuine failure survives"
_DETAIL_LONG_NAME = (
    "test_memory_validator_validates_explicit_root_within_one_timeout_"
    "and_reaps_group_with_a_long_descriptive_name"
)


def _detail_size(lines):
    return sum(len(line.encode("utf-8", "replace")) + 1 for line in lines)


def _xdist_available():
    try:
        import xdist  # noqa: F401
    except ImportError:
        return False
    return True


def _real_pytest_output(tmp_path, modules, *, xdist=None, dist=None):
    """Run the pinned pytest with the legs' flags over scratch modules.

    The rootdir is pinned to the scratch directory by its own `pytest.ini`, so
    no repository configuration and no outer run's variables shape the output.
    `dist` adds `--dist <mode>` (the bulk leg runs `--dist loadgroup`).
    """
    for name, text in modules.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    use_xdist = _xdist_available() if xdist is None else xdist
    cmd = [sys.executable, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider"]
    if use_xdist:
        cmd += ["-n", "2"]
        if dist:
            cmd += ["--dist", dist]
    cmd += sorted(modules)
    env = {k: v for k, v in _os.environ.items()
           if not k.startswith(("PYTEST_", "CCTALLY_"))}
    env["COLUMNS"] = "80"
    proc = _subprocess.run(
        cmd, cwd=str(tmp_path), env=env, capture_output=True, text=True,
        timeout=120,
    )
    return proc.stdout.splitlines()


@pytest.mark.parametrize("node_id,title", [
    ("tests/t.py::test_a", "test_a"),
    ("tests/t.py::TestA::test_b[p]", "TestA.test_b[p]"),
    ("tests/t.py::test_x[a::b]", "test_x[a::b]"),
])
def test_pytest_node_title_keeps_a_parameter_suffix_verbatim(node_id, title):
    # Detects: a parameter id containing `::` rewritten into `.`, so its
    # section header never matches the summary node and the traceback is lost.
    assert K.pytest_node_title(node_id) == title


_ORDINARY_MODULE = f'''
import pytest

MESSAGE = " ".join({_DETAIL_REAP_MESSAGE.split()!r})
SECOND = " ".join({_DETAIL_SECOND_MESSAGE.split()!r})


def helper():
    raise AssertionError(MESSAGE)


def {_DETAIL_LONG_NAME}():
    helper()


@pytest.mark.parametrize("value", [1], ids=["a::b"])
def test_param(value):
    assert value == 2


def test_prints_lookalikes():
    print("===== warnings summary =====")
    print("===== diagnostic output =====")
    print("____ fake ____")
    assert False


def test_second_genuine():
    raise ValueError(SECOND)


@pytest.fixture
def broken():
    raise RuntimeError("setup " + "exploded")


def test_uses_broken(broken):
    pass
'''


def test_private_detail_parses_real_pytest_output_for_ordinary_failures(tmp_path):
    # Detects: pytest header formats (one-underscore long titles, `::` in a
    # parameter id) and captured lookalikes (banners, fake headers) that make
    # the parser lose a failing node's traceback or hide a later failure.
    lines = _real_pytest_output(tmp_path, {"test_ordinary.py": _ORDINARY_MODULE})
    parsed = K.extract_pytest_failure_sections(lines)
    joined = "\n".join(lines)
    assert _DETAIL_REAP_MESSAGE in joined, joined  # non-vacuity
    nodes = [node for _kind, node in parsed["summary_nodes"]]
    assert len(nodes) == 5, (nodes, joined)
    titles = [section["title"] for section in parsed["sections"]]
    for kind, node in parsed["summary_nodes"]:
        title = K.pytest_node_title(node)
        assert any(t in (title, "ERROR at setup of " + title) for t in titles), (
            node, titles)
    assert parsed["unparsed_nodes"] == [], parsed["unparsed_nodes"]
    for title in titles:
        assert title.replace("_", "").strip(), titles
        assert title != "fake", titles
    by_title = {s["title"]: s for s in parsed["sections"]}
    long_tb = "\n".join(by_title[_DETAIL_LONG_NAME]["traceback"])
    assert _DETAIL_REAP_MESSAGE in long_tb, long_tb
    second = "\n".join(by_title["test_second_genuine"]["traceback"])
    assert _DETAIL_SECOND_MESSAGE in second, second
    for section in parsed["sections"]:
        tb = section["traceback"]
        assert any(line.startswith("E ") for line in tb), section
        assert any(re.match(r"^\S+\.py:\d+: ", line) for line in tb), section
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", lines)], run_id="r1")
    text = "\n".join(block)
    assert _DETAIL_REAP_MESSAGE in text and _DETAIL_SECOND_MESSAGE in text


def test_private_detail_parses_a_real_collection_error(tmp_path):
    # Detects: a collection error (no `::` node, `ERROR collecting` header)
    # parsed as nothing, so the collector's error lines are lost.
    lines = _real_pytest_output(
        tmp_path, {"test_broken_syntax.py": "def test_x(:\n    pass\n"})
    parsed = K.extract_pytest_failure_sections(lines)
    titles = [s["title"] for s in parsed["sections"]]
    assert "ERROR collecting test_broken_syntax.py" in titles, ("\n".join(lines))
    section = parsed["sections"][titles.index("ERROR collecting test_broken_syntax.py")]
    assert "SyntaxError" in "\n".join(section["traceback"]), section


def test_private_detail_names_a_real_worker_crash(tmp_path):
    # Detects: an xdist worker crash, which has no assertion frames and whose
    # report header is not the node's title, leaving the detail empty.
    pytest.importorskip("xdist")
    lines = _real_pytest_output(
        tmp_path,
        {"test_crash.py": "import os\n\ndef test_crash():\n    os._exit(1)\n"},
        xdist=True,
    )
    parsed = K.extract_pytest_failure_sections(lines)
    named = [s["title"] for s in parsed["sections"]] + parsed["unparsed_nodes"]
    assert any("test_crash" in name for name in named), "\n".join(lines)
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", lines)], run_id="r1")
    assert "crashed" in "\n".join(block), "\n".join(lines)


def _synthetic_pytest_log(sections, summary_nodes):
    """A pytest report: a FAILURES region, `sections` as (title, lines), and a
    short test summary naming `summary_nodes`."""
    lines = ["F" * len(summary_nodes), "=" * 35 + " FAILURES " + "=" * 35]
    for title, body in sections:
        lines.append("_" * 20 + " " + title + " " + "_" * 20)
        lines.extend(body)
    lines.append("=" * 25 + " short test summary info " + "=" * 25)
    lines.extend("FAILED " + node for node in summary_nodes)
    lines.append("%d failed in 0.10s" % len(summary_nodes))
    return lines


def test_private_detail_keeps_the_assertion_under_a_tight_byte_share():
    # Detects: a byte cut that drops the decisive assertion (the traceback's
    # tail) or lets a huge captured stdout displace it.
    big_tb = ["    frame_%03d = %s" % (i, "x" * 4000) for i in range(300)]
    big_tb += ["y" * 10000, "E   AssertionError: decisive", "tests/t.py:9: AssertionError"]
    small_tb = ["    def test_noisy():", ">       assert False", "E       assert False",
                "tests/t.py:20: AssertionError"]
    captured = ["-" * 30 + " Captured stdout call " + "-" * 30]
    captured += ["captured line %04d" % i for i in range(2000)]
    log = _synthetic_pytest_log(
        [("test_big", big_tb), ("test_noisy", small_tb + captured)],
        ["tests/t.py::test_big - AssertionError: decisive",
         "tests/t.py::test_noisy - assert False"],
    )
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", log)], run_id="r1", max_bytes=64 * 1024)
    assert _detail_size(block) <= 64 * 1024
    text = "\n".join(block)
    assert "---- test_big ----" in block
    assert "E   AssertionError: decisive" in block
    assert "tests/t.py:9: AssertionError" in block
    big = block[block.index("---- test_big ----"):block.index("---- test_noisy ----")]
    first_kept = next(i for i, line in enumerate(big) if line.startswith("    frame_"))
    assert re.match(r"^\[… \d+ lines omitted …\]$", big[first_kept - 1]), big[:3]
    cut = [line for line in block if line.startswith("yyyy")]
    assert cut and cut[0].endswith("bytes truncated]"), cut
    assert len(cut[0].encode("utf-8")) < 10000
    assert "captured line 1999" in text
    assert "captured line 0000" not in text
    assert "E       assert False" in block


@pytest.mark.parametrize("noisy,decisive", [
    (("pytest", "logs/pytest.log"), ("benchmark", "logs/pytest-benchmark.log")),
    (("a", "logs/a.log"), ("b", "logs/b.log")),
])
def test_private_detail_shares_bytes_between_subjects(noisy, decisive):
    # Detects: a first, noisy subject starving a later subject's decisive
    # failure of the block budget.
    if noisy[0] == "pytest":
        sections = [("test_n%02d" % i, ["    line %d %s" % (j, "n" * 900) for j in range(300)]
                     + ["E   assert noisy", "tests/t.py:%d: AssertionError" % i])
                    for i in range(60)]
        noisy_log = _synthetic_pytest_log(
            sections, ["tests/t.py::test_n%02d" % i for i in range(60)])
        decisive_log = _synthetic_pytest_log(
            [("test_bench", ["E   AssertionError: benchmark decisive",
                             "tests/b.py:3: AssertionError"])],
            ["tests/b.py::test_bench"])
        marker = "E   AssertionError: benchmark decisive"
    else:
        noisy_log = ["FAIL noisy %d %s" % (i, "n" * 900) for i in range(3000)]
        decisive_log = ["setup ok", "FAIL decisive-b: rows diverged", "  expected 3"]
        marker = "FAIL decisive-b: rows diverged"
    max_bytes = 128 * 1024
    block = K.build_private_failure_detail(
        [(noisy[0], noisy[1], noisy_log), (decisive[0], decisive[1], decisive_log)],
        run_id="r1", max_bytes=max_bytes)
    assert _detail_size(block) <= max_bytes
    assert marker in block
    head = "==== subject %s (%s) ====" % noisy
    tail = "==== subject %s (%s) ====" % decisive
    noisy_part = block[block.index(head):block.index(tail)]
    share = (max_bytes - _detail_size([block[0], block[-1]])) // 2
    assert _detail_size(noisy_part) <= share


@pytest.mark.parametrize("log,expected", [
    # The note itself, because the node id and its FAILED line also appear in
    # the summary, which renders whether or not the fallback does.
    (_synthetic_pytest_log(
        [("test_a", ["E   assert 0", "tests/t.py:2: AssertionError"])],
        ["tests/t.py::test_a - assert 0", "tests/t.py::test_ghost - boom"]),
     ["[no failure section was parsed for 1 failing nodes: tests/t.py::test_ghost; "
      "raw failure windows follow]"]),
    (["INTERNALERROR> Traceback (most recent call last):",
      "INTERNALERROR>   File \"plugin.py\", line 3, in hook",
      "INTERNALERROR> RuntimeError: plugin exploded"],
     ["INTERNALERROR> RuntimeError: plugin exploded"]),
])
def test_private_detail_falls_back_to_raw_windows_for_unparsed_failures(log, expected):
    # Detects: an empty detail for a failure pytest reported without a
    # parseable section (a node with no section, an INTERNALERROR crash).
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", log)], run_id="r1")
    subject = block[block.index("==== subject pytest (logs/pytest.log) ===="):-1]
    assert len(subject) > 1, block
    text = "\n".join(subject)
    for needle in expected:
        assert needle in text, block


def test_private_detail_keeps_harness_continuation_lines_the_scrub_redacts():
    # Detects (R6): a failing harness's free-form detail, which the scrub
    # redacts by class, lost from the private detail too.
    log = ["FAIL case-x", "    expected 3 rows, got 4", "    first diverging row: 7"]
    scrubbed = K.build_scrubbed_extract(
        {"h": log}, K.ScrubContext(), {"h": 10}, clusters={"h": None})
    assert scrubbed.count(K.UNCLASSIFIED_PLACEHOLDER) >= 2, scrubbed
    block = K.build_private_failure_detail([("h", "logs/h.log", log)], run_id="r1")
    assert "    expected 3 rows, got 4" in block
    assert "    first diverging row: 7" in block
    assert block[0].startswith("==== cctally-test-all run r1: unsanitized failure detail")
    assert block[-1] == "==== end of run r1 ===="


# --- review fixes (#1011 complete-diff review) -------------------------------

_GROUPED_MODULE = """
import pytest


@pytest.mark.xdist_group("g1")
@pytest.mark.parametrize("n", [0, 1])
def test_grouped(n):
    assert n == 5, "grouped decisive %d" % n


@pytest.mark.xdist_group("g2")
def test_grouped_alone():
    assert False, "alone decisive"


def test_plain():
    assert False, "plain decisive"
"""


def test_private_detail_parses_real_loadgroup_output(tmp_path):
    # Detects (review 1): the bulk leg runs `--dist loadgroup`, whose summary
    # prints a grouped node as `<id>@<group>` while its section header has no
    # suffix, so every grouped failure fell to the unparsed fallback.
    pytest.importorskip("xdist")
    lines = _real_pytest_output(
        tmp_path, {"test_grouped.py": _GROUPED_MODULE}, xdist=True, dist="loadgroup")
    joined = "\n".join(lines)
    assert "test_grouped.py::test_grouped[0]@g1" in joined, joined  # non-vacuity
    parsed = K.extract_pytest_failure_sections(lines)
    assert parsed["unparsed_nodes"] == [], (parsed["unparsed_nodes"], joined)
    # Summary nodes are reported by their plain ids, the form pytest accepts.
    assert sorted(node for _kind, node in parsed["summary_nodes"]) == [
        "test_grouped.py::test_grouped[0]", "test_grouped.py::test_grouped[1]",
        "test_grouped.py::test_grouped_alone", "test_grouped.py::test_plain"]
    by_title = {s["title"]: s for s in parsed["sections"]}
    for title, message in (("test_grouped[0]", "grouped decisive 0"),
                           ("test_grouped[1]", "grouped decisive 1"),
                           ("test_grouped_alone", "alone decisive"),
                           ("test_plain", "plain decisive")):
        assert any(line.startswith("E ") and message in line
                   for line in by_title[title]["traceback"]), (title, joined)
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", lines)], run_id="r1")
    assert not any(line.startswith("[no failure section") for line in block), block


def test_private_detail_strips_only_a_group_suffix_from_summary_nodes():
    # Detects (review 1): a parameter id or directory holding `@` cut as if it
    # were xdist's group suffix (xdist's rule: the last `@` follows the last
    # `]` and the last `::`), losing the node's section.
    cases = (
        ("tests/t.py::test_x[a@b]", "test_x[a@b]"),
        ("tests/t.py::test_x[a@b]@g", "test_x[a@b]"),
        ("tests/a@b/t.py::test_y@g-1", "test_y"),
        ("tests/t.py::Cls::test_z@f17-3", "Cls.test_z"),
    )
    sections = [(title, ["E   assert 0", "tests/t.py:1: AssertionError"])
                for _node, title in cases]
    parsed = K.extract_pytest_failure_sections(
        _synthetic_pytest_log(sections, [node for node, _title in cases]))
    assert parsed["unparsed_nodes"] == [], parsed["unparsed_nodes"]
    assert [title for _node, title in cases] == [s["title"] for s in parsed["sections"]]


def test_private_detail_keeps_a_collection_error_path_holding_an_at_sign():
    # Detects (#1011 recheck, Codex P2): a collection error's path holding `@`
    # cut as if it were xdist's group suffix (a path-only id has no `]` or
    # `::`), so its genuine `ERROR collecting` header failed the summary check
    # and the collector's traceback fell to the raw fallback windows.
    log = [
        "==================================== ERRORS ====================================",
        "_____________________ ERROR collecting tests/a@b/test_bad.py _____________________",
        "tests/a@b/test_bad.py:1: in <module>",
        "    import nope",
        "E   ModuleNotFoundError: No module named 'nope'",
        "=========================== short test summary info ============================",
        "ERROR tests/a@b/test_bad.py - ModuleNotFoundError: No module named 'nope'",
        "1 error in 0.10s",
    ]
    parsed = K.extract_pytest_failure_sections(log)
    assert parsed["unparsed_nodes"] == [], parsed["unparsed_nodes"]
    assert parsed["summary_nodes"] == [("ERROR", "tests/a@b/test_bad.py")], parsed["summary_nodes"]
    assert [s["title"] for s in parsed["sections"]] == ["ERROR collecting tests/a@b/test_bad.py"]


def test_private_detail_fallback_renders_the_summary_once():
    # Detects (review 2): the raw fallback windows already holding the
    # summary's FAILED lines, then the summary rendered again after them.
    log = _synthetic_pytest_log(
        [("test_a", ["E   assert 0", "tests/t.py:2: AssertionError"])],
        ["tests/t.py::test_a - assert 0", "tests/t.py::test_ghost - boom"])
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", log)], run_id="r1")
    assert any(line.startswith("[no failure section was parsed") for line in block), block
    assert block.count("FAILED tests/t.py::test_ghost - boom") == 1, block
    assert block.count("FAILED tests/t.py::test_a - assert 0") == 1, block


def test_private_detail_a_mid_log_lookalike_banner_stays_captured_content():
    # Detects (review 4): a captured `warnings summary` banner or pytest
    # counter line in an EARLIER section closing the FAILURES region, so a
    # later genuine section is lost. Deterministic, unlike the real-output
    # case, where xdist's completion order may put the printing test last.
    captured = ["-" * 30 + " Captured stdout call " + "-" * 30,
                "=" * 30 + " warnings summary " + "=" * 30,
                "3 passed in 0.50s",
                "captured after the lookalikes"]
    log = _synthetic_pytest_log(
        [("test_prints", ["E   assert printed", "tests/t.py:3: AssertionError"] + captured),
         ("test_later", ["E   assert later", "tests/t.py:9: AssertionError"])],
        ["tests/t.py::test_prints - assert printed", "tests/t.py::test_later - assert later"])
    parsed = K.extract_pytest_failure_sections(log)
    assert [s["title"] for s in parsed["sections"]] == ["test_prints", "test_later"], parsed
    assert parsed["unparsed_nodes"] == [] and not parsed["empty_region"], parsed
    assert parsed["sections"][0]["captured"] == [captured], parsed["sections"][0]
    assert "E   assert later" in parsed["sections"][1]["traceback"]


# --- #1122: original-log indices for the scrubbed extract's selector ---------

_INDEX_KEYS = ("start", "stop", "traceback_stop", "captured_ranges", "locator")


def _section_indices(parsed):
    return [{key: section[key] for key in _INDEX_KEYS}
            for section in parsed["sections"]]


@pytest.mark.parametrize("line,expected", [
    ("tests/test_x.py:279: AssertionError", True),
    ("tests/test_x.py:12: Failed", True),
    ("tests/test_x.py:240: in helper", True),
    ("tests/test_x.py:5: ", False),
    ("E       AssertionError: assert False", False),
    ("    tests/test_x.py:3: AssertionError", False),
    ('File "x", line 3', False),
    ("pa th:3: x", False),
    (":3: x", False),
    ("tests/test_x.py:3x: x", False),
    ("tests/test_x.py: x", False),
])
def test_is_pytest_location_line_accepts_only_the_frame_shape(line, expected):
    # Detects: a locator scan that anchors a section on an `E` line, a source
    # line or a long-form non-final entry, or misses `Failed`/`in helper`.
    assert K.is_pytest_location_line(line) is expected


_INDEX_MODULE = '''
import warnings


def test_fails():
    print("captured hello")
    assert 1 == 2


def test_warns():
    for i in range(12):
        warnings.warn("distinct warning %d" % i, UserWarning)
'''


def test_pytest_failure_sections_index_real_pytest_output(tmp_path):
    # Detects: section indices that do not address the real log (a header,
    # locator or captured boundary off by one under xdist's `[gw]` line or a
    # long warnings summary), so the extract anchors on the wrong line.
    lines = _real_pytest_output(tmp_path, {"test_index.py": _INDEX_MODULE})
    joined = "\n".join(lines)
    assert "distinct warning 11" in joined, joined  # non-vacuity: >10 warnings
    parsed = K.extract_pytest_failure_sections(lines)
    assert [s["title"] for s in parsed["sections"]] == ["test_fails"], joined
    section = parsed["sections"][0]
    start = next(i for i, line in enumerate(lines)
                 if line.startswith("_") and " test_fails " in line)
    captured = next(i for i, line in enumerate(lines)
                    if line.startswith("-") and " Captured stdout call " in line)
    closing = next(i for i, line in enumerate(lines)
                   if i > start and line.startswith("=") and " warnings summary " in line)
    locators = [i for i in range(start, captured)
                if lines[i].startswith("test_index.py:")
                and lines[i].endswith(": AssertionError")]
    assert len(locators) == 1, joined
    assert _section_indices(parsed) == [{
        "start": start, "stop": closing, "traceback_stop": captured,
        "captured_ranges": [(captured, closing)], "locator": locators[0],
    }], joined
    assert lines[captured + 1] == "captured hello"
    row = next(i for i, line in enumerate(lines)
               if line.startswith("FAILED test_index.py::test_fails"))
    assert parsed["summary_rows"] == [row], joined
    last = max(i for i, line in enumerate(lines) if line.strip())
    assert parsed["counts"] == last and " in " in lines[last], joined


def test_pytest_failure_sections_index_errors_then_failures():
    # Detects: an ERRORS→FAILURES transition charged to the earlier section,
    # or summary rows and counts misindexed in a mixed report.
    log = [
        "E.F",
        "=" * 30 + " ERRORS " + "=" * 30,
        "_" * 20 + " ERROR at setup of test_a " + "_" * 20,
        "    @pytest.fixture",
        "    def broken():",
        ">       raise RuntimeError('x')",
        "E       RuntimeError: x",
        "",
        "t.py:4: RuntimeError",
        "=" * 30 + " FAILURES " + "=" * 30,
        "_" * 20 + " test_b " + "_" * 20,
        "    def test_b():",
        ">       assert 0",
        "E       assert 0",
        "",
        "t.py:9: AssertionError",
        "=" * 25 + " short test summary info " + "=" * 25,
        "FAILED t.py::test_b - assert 0",
        "ERROR t.py::test_a - RuntimeError: x",
        "1 failed, 1 error in 0.10s",
    ]
    parsed = K.extract_pytest_failure_sections(log)
    assert _section_indices(parsed) == [
        {"start": 2, "stop": 9, "traceback_stop": 9, "captured_ranges": [],
         "locator": 8},
        {"start": 10, "stop": 16, "traceback_stop": 16, "captured_ranges": [],
         "locator": 15},
    ]
    assert parsed["summary_rows"] == [17, 18]
    assert parsed["counts"] == 19


def test_pytest_failure_sections_index_a_collection_error():
    # Detects: a collection error's locator missed because its `E` line
    # follows the location rather than preceding it.
    log = [
        "=" * 30 + " ERRORS " + "=" * 30,
        "_" * 20 + " ERROR collecting tests/test_bad.py " + "_" * 20,
        "tests/test_bad.py:1: in <module>",
        "    import nope",
        "E   ModuleNotFoundError: No module named 'nope'",
        "=" * 25 + " short test summary info " + "=" * 25,
        "ERROR tests/test_bad.py - ModuleNotFoundError: No module named 'nope'",
        "!" * 20 + " Interrupted: 1 error during collection " + "!" * 20,
        "1 error in 0.10s",
    ]
    parsed = K.extract_pytest_failure_sections(log)
    assert _section_indices(parsed) == [
        {"start": 1, "stop": 5, "traceback_stop": 5, "captured_ranges": [],
         "locator": 2},
    ]
    assert parsed["summary_rows"] == [6]
    assert parsed["counts"] == 8


def test_pytest_failure_sections_never_take_a_locator_from_captured_output():
    # Detects: a locator-shaped line in captured output anchoring the
    # section, and a captured repeat of the node's title not anchoring on
    # its own (it is a section by the summary's set-membership rule).
    log = [
        "=" * 30 + " FAILURES " + "=" * 30,
        "_" * 20 + " test_c " + "_" * 20,
        "    def test_c():",
        ">       assert 0",
        "E       assert 0",
        "",
        "t.py:3: AssertionError",
        "-" * 20 + " Captured stdout call " + "-" * 20,
        "t.py:99: AssertionError",
        "_" * 20 + " test_c " + "_" * 20,
        "more captured",
        "=" * 25 + " short test summary info " + "=" * 25,
        "FAILED t.py::test_c - assert 0",
        "1 failed in 0.10s",
    ]
    parsed = K.extract_pytest_failure_sections(log)
    assert _section_indices(parsed) == [
        {"start": 1, "stop": 9, "traceback_stop": 7, "captured_ranges": [(7, 9)],
         "locator": 6},
        {"start": 9, "stop": 11, "traceback_stop": 11, "captured_ranges": [],
         "locator": None},
    ]
    assert parsed["summary_rows"] == [12]
    assert parsed["counts"] == 13


_NO_SUMMARY_CAPTURED_COUNTS_LOG = [
    "=" * 30 + " FAILURES " + "=" * 30,
    "_" * 20 + " test_d " + "_" * 20,
    ">       assert 0",
    "E       assert 0",
    "t.py:5: AssertionError",
    "_" * 20 + " test_e " + "_" * 20,
    "E       assert 1",
    "t.py:8: AssertionError",
    "-" * 20 + " Captured stdout call " + "-" * 20,
    "2 passed in 0.10s",
    "3 passed in 0.20s",
]


def test_pytest_failure_sections_without_a_summary_have_no_counts():
    # Detects: a cut-off leg's captured count-shaped text taken for the
    # counts line (no summary means no counts line), or the no-summary rule
    # (every syntactic header accepted) lost.
    parsed = K.extract_pytest_failure_sections(_NO_SUMMARY_CAPTURED_COUNTS_LOG)
    assert parsed["summary_rows"] == []
    assert parsed["counts"] is None
    assert _section_indices(parsed) == [
        {"start": 1, "stop": 5, "traceback_stop": 5, "captured_ranges": [],
         "locator": 4},
        {"start": 5, "stop": 9, "traceback_stop": 8, "captured_ranges": [(8, 9)],
         "locator": 7},
    ]


# --- #1122 T3: the pytest extract selector -----------------------------------


def _select(lines, budget, session_ranges=()):
    """`pytest_extract_selection` with the builder's own inputs."""
    return K.pytest_extract_selection(
        lines, budget, K.select_failure_windows(lines, failing=True),
        K.extract_pytest_failure_sections(lines), list(session_ranges))


def _located_section(title, line, before=(), after=()):
    return (title, list(before) + [">       assert 0", "E       assert 0",
                                   "t.py:%d: AssertionError" % line] + list(after))


# 0 "FFFF", 1 FAILURES, sections at 2/6/10 (locators 5/9/13), 14 the summary
# banner, rows 15-18 (18 a crash row with no section), 19 the counts line.
_THREE_AND_A_CRASH = _synthetic_pytest_log(
    [_located_section("test_a", 1), _located_section("test_b", 2),
     _located_section("test_c", 3)],
    ["t.py::test_a - assert 0", "t.py::test_b - assert 0",
     "t.py::test_c - assert 0", "t.py::test_ghost - worker crashed"])


@pytest.mark.parametrize("budget,expected", [
    # Below capacity: counts, then anchor, row, anchor, row, anchor first.
    (7, {19, 5, 15, 9, 16}),
    # Anchors run out first; the longer group (rows) continues alone.
    (10, {19, 5, 15, 9, 16, 13, 17, 18}),
])
def test_pytest_extract_selection_alternates_anchors_and_rows(budget, expected):
    # Detects: rows (or anchors) admitted as a block ahead of the other group,
    # so a short budget names failing nodes but keeps no locator, or keeps
    # locators but no row; and a crash row with no section dropped.
    session, selected = _select(_THREE_AND_A_CRASH, budget)
    assert session == set()
    assert selected == expected


def test_pytest_extract_selection_keeps_a_crash_row_beside_a_parsed_failure():
    # Detects: an unparsed crash row (no section) lost when the guarantee's
    # capacity (1 + rows + sections) is met.
    log = _synthetic_pytest_log(
        [_located_section("test_a", 4, before=["    x = 1"] * 6)],
        ["t.py::test_a - assert 0", "t.py::test_ghost - worker crashed"])
    # 0, 1, header 2, 3-8 context, 9 >, 10 E, 11 locator, 12 banner, 13-14
    # rows, 15 counts.
    _session, selected = _select(log, 2 + 4)
    assert selected == {15, 11, 13, 14}


def test_pytest_extract_selection_anchors_a_section_without_a_locator_at_its_header():
    # Detects: a section with no location line (an xdist crash report, a
    # bare `E` report) skipped by the anchor step.
    log = _synthetic_pytest_log(
        [("test_a", [">       assert 0", "E       assert 0"])],
        ["t.py::test_a - assert 0"])
    # 0, 1, header 2, 3, 4, 5 banner, 6 row, 7 counts.
    assert _select(log, 2 + 2)[1] == {7, 2}
    assert _select(log, 2 + 3)[1] == {7, 2, 6}


# 0 "FF", 1 FAILURES, test_a: header 2, 3 context, 4 locator (`in <module>`),
# 5 and 6 after it; test_b: header 7, 8 `>`, 9 locator; 10 the summary
# banner, rows 11-12, 13 counts.
_NEAREST_LOG = [
    "FF",
    "=" * 30 + " FAILURES " + "=" * 30,
    "_" * 20 + " test_a " + "_" * 20,
    "    setup_a()",
    "t.py:1: in <module>",
    "    import nope",
    "E   ModuleNotFoundError: No module named 'nope'",
    "_" * 20 + " test_b " + "_" * 20,
    ">       assert 0",
    "t.py:9: AssertionError",
    "=" * 25 + " short test summary info " + "=" * 25,
    "FAILED t.py::test_a - ModuleNotFoundError: No module named 'nope'",
    "FAILED t.py::test_b - assert 0",
    "2 failed in 0.10s",
]


@pytest.mark.parametrize("budget,expected", [
    # counts, anchors and rows, both headers, then round 1: test_a's nearest
    # (3 beats 5 on the tie, the earlier index) and test_b's only line (8).
    (11, {13, 4, 11, 9, 12, 2, 7, 3, 8}),
    # Round 2: test_b has dropped out, test_a takes 5.
    (12, {13, 4, 11, 9, 12, 2, 7, 3, 8, 5}),
    (13, {13, 4, 11, 9, 12, 2, 7, 3, 8, 5, 6}),
])
def test_pytest_extract_selection_round_robins_nearest_context(budget, expected):
    # Detects: one long traceback consuming every context slot before a
    # second section gets any, or context taken away from the anchor (the
    # locator's neighbours lost to the traceback's opening lines).
    assert _select(_NEAREST_LOG, budget)[1] == expected


def test_pytest_extract_selection_handles_errors_with_failures():
    # Detects: an ERRORS section's anchor or its `ERROR` row lost beside a
    # FAILURES section.
    log = [
        "E.F",
        "=" * 30 + " ERRORS " + "=" * 30,
        "_" * 20 + " ERROR at setup of test_a " + "_" * 20,
        "    @pytest.fixture",
        "    def broken():",
        ">       raise RuntimeError('x')",
        "E       RuntimeError: x",
        "",
        "t.py:4: RuntimeError",
        "=" * 30 + " FAILURES " + "=" * 30,
        "_" * 20 + " test_b " + "_" * 20,
        "    def test_b():",
        ">       assert 0",
        "E       assert 0",
        "",
        "t.py:9: AssertionError",
        "=" * 25 + " short test summary info " + "=" * 25,
        "FAILED t.py::test_b - assert 0",
        "ERROR t.py::test_a - RuntimeError: x",
        "1 failed, 1 error in 0.10s",
    ]
    assert _select(log, 2 + 5)[1] == {19, 8, 17, 15, 18}


def test_pytest_extract_selection_orders_a_merged_window_from_its_hard_marker():
    # Detects: a merged window whose first marker is supplemental (`WARN:`)
    # ordered from that first marker, so the window step spends its slots far
    # from the failure; the window's anchor is its last hard marker.
    log = ["." * 72 + " [%3d%%]" % i for i in range(50)]
    log += ["WARN: slow fixture"]                                     # 50
    log += ["ok %d" % i for i in range(49)]                           # 51..99
    log += ["=" * 30 + " FAILURES " + "=" * 30,                       # 100
            "_" * 20 + " test_a " + "_" * 20,                         # 101
            ">       assert 0", "E       assert 0",                   # 102, 103
            "t.py:1: AssertionError",                                 # 104
            "=" * 25 + " short test summary info " + "=" * 25,       # 105
            "FAILED t.py::test_a - assert 0",                         # 106
            "1 failed in 0.10s"]                                      # 107
    windows = K.select_failure_windows(log, failing=True)
    assert [(w["start"], w["end"], w["marker_index"], w["kind"])
            for w in windows] == [(10, 107, 50, "hard")]  # non-vacuity
    assert _select(log, 11)[1] == set(range(99, 108))


@pytest.mark.parametrize("budget,expected", [(2, set()), (3, {13})])
def test_pytest_extract_selection_at_the_smallest_budgets(budget, expected):
    # Detects: a selection over the body (label and notice take two lines),
    # or a counts line not taking the first slot.
    assert _select(_NEAREST_LOG, budget) == (set(), expected)


def test_pytest_extract_selection_keeps_every_locator_at_the_guarantee():
    # Detects (A3): a selection that keeps the first and last failure's
    # locator but loses a middle one, at a budget holding the guarantee's
    # capacity (1 + rows + sections) but not the tracebacks.
    context = ["    line_%02d = step(%d)" % (i, i) for i in range(20)]
    log = _synthetic_pytest_log(
        [_located_section("test_%d" % n, n, before=context) for n in (101, 202, 303)],
        ["t.py::test_%d - assert 0" % n for n in (101, 202, 303)])
    parsed = K.extract_pytest_failure_sections(log)
    locators = [s["locator"] for s in parsed["sections"]]
    assert [log[i] for i in locators] == [
        "t.py:101: AssertionError", "t.py:202: AssertionError",
        "t.py:303: AssertionError"]
    rows = parsed["summary_rows"]
    _session, selected = _select(log, 2 + 1 + len(rows) + len(locators))
    assert selected == {parsed["counts"]} | set(locators) | set(rows)


def test_pytest_extract_selection_without_a_summary_spends_its_slot_on_an_anchor():
    # Detects: a cut-off leg's captured count-shaped line taking the one body
    # slot from the genuine anchor.
    assert _select(_NO_SUMMARY_CAPTURED_COUNTS_LOG, 3) == (set(), {4})


def test_guard_extract_publishes_todays_rendering_only_on_a_byte_cut():
    # #1122 T6. Detects: a new rendering that reaches the byte ceiling
    # published anyway (the cut then removes later subjects' blocks), or the
    # legacy rendering published when the new one fits.
    legacy = ["---- pytest ----", "legacy"]
    fits = ["---- pytest ----", "x" * 100]
    cut = ["---- pytest ----"] + ["-" * 3000] * 175
    assert K.bound_extract_lines(cut)[1]["truncated"]  # non-vacuity
    assert K.guard_extract(cut, legacy) is legacy
    assert K.guard_extract(fits, legacy) is fits
    assert K.guard_extract(cut, None) is cut


def test_omission_notice_keeps_todays_kept_bytes():
    # Detects: the kept R1 drifting from the bytes every consumer pins.
    assert K._omission_notice(42, "logs/share.log", False) == (
        "[OMITTED: 42 lines outside the retained blocks; "
        "full log retained at logs/share.log]")


def test_omission_notice_promises_nothing_for_temporary_evidence():
    # #1122 T7 (A7). Detects: an extract from a run whose evidence directory
    # is temporary (a hosted job, a supervised runner run) telling its reader
    # the full log is retained, and a notice wording the validator refuses.
    temporary = K._omission_notice(42, "logs/pytest-benchmark.log", True)
    assert temporary == (
        "[OMITTED: 42 lines outside the retained blocks; "
        "the full log, logs/pytest-benchmark.log, may not outlive this run]")
    kept = K._omission_notice(42, "logs/pytest-benchmark.log", False)
    assert K.validate_export([kept, temporary], ROOTS) == []


def _evidence_tree(tmp_path):
    temp = tmp_path / "runner-temp"
    run = tmp_path / "run-dir"
    durable = tmp_path / "durable"
    for path in (temp / "a", run / "b", durable / "c"):
        path.mkdir(parents=True)
    # A durable-looking spelling that resolves into the temporary root, and a
    # spelling inside the temporary root that resolves to durable storage.
    (durable / "into-temp").symlink_to(temp / "a")
    (temp / "out-to-durable").symlink_to(durable / "c")
    return str(temp), str(run), durable


@pytest.mark.parametrize("where,runner_temp,run_dir,expected", [
    ("runner-temp/a", True, False, True),
    ("run-dir/b", False, True, True),
    ("durable/c", True, True, False),
    ("runner-temp/a", False, False, False),
    ("durable/into-temp", True, False, True),
    ("runner-temp/out-to-durable", True, False, True),
])
def test_evidence_logs_discarded_classifies_both_spellings(
        tmp_path, where, runner_temp, run_dir, expected):
    # #1122 T7 (5.8). Detects: a temporary evidence directory read as kept
    # (its logs then promised to outlive the run), through either the
    # spelling R5 prints or the real path it resolves to; or an empty
    # variable taken as a root that contains everything.
    temp, run, _durable = _evidence_tree(tmp_path)
    evidence = str(tmp_path / where / "evidence")
    _os.makedirs(evidence, exist_ok=True)
    assert K.evidence_logs_discarded(
        evidence, temp if runner_temp else "", run if run_dir else None,
    ) is expected


@pytest.mark.parametrize("budget,expected_kept,notice_at", [
    # Index 0 unselected: the notice opens the block.
    (11, [2, 3, 4, 7, 8, 9, 11, 12, 13], 0),
])
def test_build_scrubbed_extract_emits_a_section_block_in_log_order(
        budget, expected_kept, notice_at):
    # Detects: selected lines emitted out of log order, a second notice, a
    # wrong omitted count, or a pytest log with sections still rendered by
    # the cluster path.
    ctx = K.ScrubContext()
    out = K.build_scrubbed_extract(
        {"pytest": _NEAREST_LOG}, ctx, {"pytest": budget},
        clusters={"pytest": K.select_failure_windows(_NEAREST_LOG, failing=True)})
    notice = ("[OMITTED: %d lines outside the retained blocks; "
              "full log retained at logs/pytest.log]"
              % (len(_NEAREST_LOG) - len(expected_kept)))
    body = [K.scrub_line(_NEAREST_LOG[i], ctx) for i in expected_kept]
    body.insert(notice_at, notice)
    assert out == ["---- pytest ----"] + body
    assert len(out) == budget


def test_build_scrubbed_extract_places_the_notice_after_the_leading_run():
    # Detects: the notice placed first when the block opens with retained
    # lines, so the omitted run it describes is misplaced.
    log = ["ERROR conftest import failed"]                            # 0
    log += ["ok %d" % i for i in range(1, 301)]                       # 1..300
    log += ["=" * 30 + " FAILURES " + "=" * 30,                       # 301
            "_" * 20 + " test_a " + "_" * 20,                         # 302
            ">       assert 0", "E       assert 0",                   # 303, 304
            "t.py:1: AssertionError",                                 # 305
            "=" * 25 + " short test summary info " + "=" * 25,       # 306
            "FAILED t.py::test_a - assert 0",                         # 307
            "1 failed in 0.10s"]                                      # 308
    windows = K.select_failure_windows(log, failing=True)
    assert [(w["start"], w["end"]) for w in windows] == [(0, 200), (267, 308)]
    # Six section/summary lines, the rest of the later window (36), then the
    # earlier window from its marker: 0 and 1.
    budget = 2 + 6 + 36 + 2
    kept = [0, 1] + list(range(267, 309))
    _session, selected = _select(log, budget)
    assert selected == set(kept)
    ctx = K.ScrubContext()
    out = K.build_scrubbed_extract(
        {"pytest": log}, ctx, {"pytest": budget}, clusters={"pytest": windows})
    notice = ("[OMITTED: %d lines outside the retained blocks; "
              "full log retained at logs/pytest.log]" % (len(log) - len(kept)))
    assert out == (["---- pytest ----"]
                   + [K.scrub_line(log[i], ctx) for i in (0, 1)] + [notice]
                   + [K.scrub_line(log[i], ctx) for i in range(267, 309)])


def test_build_scrubbed_extract_sections_false_is_the_ordinary_cluster_selection():
    # Detects: the legacy rendering the byte guard falls back to drifting
    # from the ordinary cluster selection. A literal oracle (#1128): one
    # merged window (0, 13) whose first hard line is 11, a body of 9, so the
    # cut keeps the 8 lines before the marker and the marker: [3, 12), R1(5).
    ctx = K.ScrubContext()
    windows = K.select_failure_windows(_NEAREST_LOG, failing=True)
    assert [(w["start"], w["end"], w["marker_index"], w["kind"])
            for w in windows] == [(0, 13, 11, "hard")]
    out = K.build_scrubbed_extract(
        {"pytest": _NEAREST_LOG}, ctx, {"pytest": 11},
        clusters={"pytest": windows}, sections=False)
    assert out == (["---- pytest ----",
                    "[OMITTED: 5 lines outside the retained blocks; "
                    "full log retained at logs/pytest.log]"]
                   + [K.scrub_line(line, ctx) for line in _NEAREST_LOG[3:12]])


def test_private_detail_a_partial_window_never_renders_without_its_marker():
    # Detects (review 6): the harness window that no longer fits rendering
    # the short lines around its marker when the marker itself did not fit,
    # an excerpt that names no failure.
    log = ["FAIL first: rows diverged"]
    log += ["filler %03d" % i for i in range(1, 301)]
    log += ["FAIL second: " + "z" * 3000]
    log += ["after %d" % i for i in range(10)]
    block = K.build_private_failure_detail([("h", "logs/h.log", log)], run_id="r1",
                                           max_bytes=4096)
    assert _detail_size(block) <= 4096
    assert "FAIL first: rows diverged" in block  # non-vacuity: window 1 fits
    assert not any(line.startswith("FAIL second") for line in block), block
    assert "filler 300" not in block and "after 0" not in block, block


def test_private_detail_parses_a_header_longer_than_a_line_cut():
    # Detects (review 7): lines cut to MAX_LINE_BYTES before parsing, so a
    # header longer than that (a huge parameter id) lost its closing `_` and
    # the node's traceback fell to the unparsed fallback.
    param = "p" * (K.MAX_LINE_BYTES + 900)
    log = _synthetic_pytest_log(
        [("test_param[%s]" % param, ["E   assert 0", "tests/t.py:4: AssertionError"])],
        ["tests/t.py::test_param[%s] - assert 0" % param])
    assert len(log[2].encode()) > K.MAX_LINE_BYTES  # the header itself is long
    parsed = K.extract_pytest_failure_sections(log)
    assert parsed["unparsed_nodes"] == [], parsed["unparsed_nodes"][:1]
    max_bytes = 64 * 1024
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", log)], run_id="r1", max_bytes=max_bytes)
    assert _detail_size(block) <= max_bytes
    assert "E   assert 0" in block
    assert not any(line.startswith("[no failure section") for line in block), block
    # Rendering still cuts every line.
    cap = K.MAX_LINE_BYTES + len(" … [99999 bytes truncated]".encode())
    assert all(len(line.encode()) <= cap for line in block)
    assert any(line.startswith("---- test_param[ppp") and line.endswith("bytes truncated]")
               for line in block), [line[:40] for line in block]


def test_private_detail_parses_pathological_lines_in_linear_time():
    # Detects (review 8): a backtracking header pattern, quadratic in a line's
    # length, which an uncut 64 KiB line turned into minutes of CPU for one
    # failing run. No timing is pinned: the suite's per-test timeout is the
    # detector, and a linear parser finishes in milliseconds.
    size = 64 * 1024
    bad = [
        "_ " + "a" * size,                 # a header opening, never closed
        "_ " + "a _" * (size // 3),         # frame-separator-like runs
        "= " + "x" * size,                  # a banner opening, never closed
    ]
    # A counter line closes the region (no genuine header follows), so it
    # goes after the summary, where it is only a summary line.
    counter = "1 failed in 0.1s" + " =x" * (size // 3)
    log = _synthetic_pytest_log(
        [("test_a", bad * 20 + ["E   assert 0", "tests/t.py:1: AssertionError"])],
        ["tests/t.py::test_a - assert 0"]) + [counter] + bad * 4
    parsed = K.extract_pytest_failure_sections(log)
    assert [s["title"] for s in parsed["sections"]] == ["test_a"]
    block = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", log)], run_id="r1")
    assert "E   assert 0" in block


# --------------------------------------------- the session-violation block (#1109)
#
# `tests/conftest.py` `pytest_sessionfinish` prints the controller's
# session-level violations ahead of everything `pytest_terminal_summary`
# prints, so in a real bulk leg the block sits behind about 370 progress lines
# and ahead of a long `warnings summary`: outside both marker-less windows.

_SV_ISOLATION_HEADER = (
    "isolation contract violated after the reporting test finished (#529 S4):"
)
_SV_HYGIENE_HEADER = "temp hygiene violated outside any single test (#963):"
_SV_PAYLOAD = "secret-1109"
_SV_ISOLATION_DIAGNOSTIC = (
    "  write violation: open -> /Users/someone/secret-1109/late.txt "
    "(node=<no active test> worker=main pid=4242)"
)
_SV_HYGIENE_DIAGNOSTIC = (
    "  temp hygiene: /tmp/x/stray left 1 entry by <session backstop>"
)
# Indented, so it is block continuation rather than pytest's counts line, and
# kept verbatim by the counters rule under every context.
_SV_CONTINUATION = "  3 passed in 0.10s"
_SV_COUNTS = "26565 passed, 9 skipped, 3810 warnings in 1331.15s"
_SV_STORM_RE = re.compile(r"^  1\d{4} passed in 0\.10s$")


def _session_violation_log(*, failures=0, sgr=False, storm=0):
    """A `-q -rfE` bulk-leg log carrying the controller's session block.

    400 progress lines, the agentmem line, the block (both headers), then
    optionally a FAILURES region, a 1,500-line warnings summary, optionally
    the short test summary, and the counts line. `sgr` wraps the block as
    `write_line(..., red=True)` prints it; `storm` adds distinct continuation
    lines under the isolation header.
    """
    lines = ["." * 72 + "  [%3d%%]" % (i * 100 // 400) for i in range(1, 401)]
    lines.append("agentmem contract: required — agentmem is present, so the "
                 "agentmem-gated tests ran")
    block = [
        _SV_ISOLATION_HEADER,
        _SV_ISOLATION_DIAGNOSTIC,
        "    written by thread 'late-writer'",
        "    started at tests/test_x.py:10",
        "    write stack: tests/test_x.py:12 in late",
        _SV_CONTINUATION,
    ]
    block += ["  %d passed in 0.10s" % (10000 + i) for i in range(storm)]
    block += [_SV_HYGIENE_HEADER, _SV_HYGIENE_DIAGNOSTIC]
    if sgr:
        block[0] = "\x1b[31m" + block[0]
        block[-1] = block[-1] + "\x1b[0m"
    lines += block
    lines.append("")
    if failures:
        lines.append("=" * 30 + " FAILURES " + "=" * 30)
        for k in range(failures):
            lines += [
                "_" * 20 + " test_f%d " % k + "_" * 20,
                "",
                "    def test_f%d():" % k,
                ">       assert False",
                "E   AssertionError: decisive %d" % k,
                "",
                "tests/test_f.py:%d: AssertionError" % (k + 1),
            ]
    lines.append("=" * 30 + " warnings summary " + "=" * 30)
    warnings_lines = []
    i = 0
    while len(warnings_lines) < 1500:
        warnings_lines += [
            "tests/test_w.py::test_w[%d]" % i,
            "  tests/test_w.py:3: UserWarning: w%d" % i,
            "    warnings.warn(...)",
            "",
        ]
        i += 1
    lines += warnings_lines[:1500]
    if failures:
        lines.append("=" * 25 + " short test summary info " + "=" * 25)
        lines += ["FAILED tests/test_f.py::test_f%d - AssertionError: decisive %d"
                  % (k, k) for k in range(failures)]
        lines.append("%d failed, %s" % (failures, _SV_COUNTS))
    else:
        lines.append(_SV_COUNTS)
    return lines


def _sv_block(lines):
    """The block's own lines, as the builder printed them (no SGR)."""
    return lines[lines.index(_SV_ISOLATION_HEADER):
                 lines.index(_SV_HYGIENE_DIAGNOSTIC) + 1]


_SV_REAL_CTX = []


def _sv_real_ctx():
    """The repository's real disclosure context, built once."""
    if not _SV_REAL_CTX:
        _SV_REAL_CTX.append(K.ScrubContext(
            roots=ROOTS,
            is_public_path=K.build_disclosure_predicate(str(REPO)),
            known_tokens=K.build_known_tokens(str(REPO)),
        ))
    return _SV_REAL_CTX[0]


def _sv_closed_ctx():
    return K.ScrubContext(roots=ROOTS)


def _sv_ctx(name):
    return _sv_real_ctx() if name == "real" else _sv_closed_ctx()


def _sv_extract(subject, lines, ctx):
    """`build_scrubbed_extract` with the bridge's own call shape
    (`_subject_windows` → `allocate_budget` with BLOCK_OVERHEAD_LINES), on
    production demand (`subject_failure_windows`, #1122)."""
    windows, hard, supplemental, extra = K.subject_failure_windows(subject, lines)
    alloc = K.allocate_budget(
        [{"name": subject, "hard": hard + 2, "supplemental": supplemental,
          "extra": extra}])
    out = K.build_scrubbed_extract(
        {subject: lines}, ctx, alloc,
        log_names={subject: "logs/%s.log" % subject},
        clusters={subject: windows},
    )
    return out, alloc


def test_private_detail_keeps_a_session_violation_block_ahead_of_a_long_warning_section():
    """Detects #1109: a controller session-violation block outside the first
    40 and last 200 lines of a no-failing-node log is lost from the private
    detail, so a `pytest-no-failing-node-ids` failure reaches the maintainer
    with no cause."""
    lines = _session_violation_log()
    start = lines.index(_SV_ISOLATION_HEADER)
    assert K.WINDOW_BEFORE_LINES < start < len(lines) - K.WINDOW_AFTER_LINES
    detail = set(K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", lines)], run_id="r1"))
    missing = [line for line in _sv_block(lines) if line not in detail]
    assert not missing, missing


def test_private_detail_keeps_the_session_block_beside_parsed_failures():
    """Detects the loss when named failures coexist: every section parses, so
    the raw-window fallback never runs and the session block never renders."""
    lines = _session_violation_log(failures=2)
    detail = set(K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", lines)], run_id="r1"))
    for k in range(2):
        assert "E   AssertionError: decisive %d" % k in detail
    missing = [line for line in _sv_block(lines) if line not in detail]
    assert not missing, missing


@pytest.mark.parametrize("subject,ctx_name,failures", [
    ("pytest", "real", 0),
    ("pytest", "closed", 0),
    ("benchmark", "real", 0),
    ("benchmark", "closed", 0),
    ("pytest", "real", 2),
])
def test_scrubbed_extract_keeps_the_session_headers_and_their_first_diagnostics(
        subject, ctx_name, failures):
    """Detects a console/export loss of the session block, body lines dropped
    behind retained headers, failing node names pushed out by the session
    reservation, and any disclosure of the block's private payload."""
    lines = _session_violation_log(failures=failures)
    ctx = _sv_ctx(ctx_name)
    out, _alloc = _sv_extract(subject, lines, ctx)
    for header, diagnostic in ((_SV_ISOLATION_HEADER, _SV_ISOLATION_DIAGNOSTIC),
                               (_SV_HYGIENE_HEADER, _SV_HYGIENE_DIAGNOSTIC)):
        assert header in out, out[:12]
        at = out.index(header)
        assert out[at + 1] == K.scrub_line(diagnostic, ctx), out[at:at + 2]
    assert _SV_CONTINUATION in out
    assert lines[-1] in out
    if failures:
        for line in lines:
            if line.startswith("FAILED "):
                assert K.scrub_line(line, ctx) in out, line
        # #1122 T4: the failing sections' locators beside the session block.
        for k in range(failures):
            locator = "tests/test_f.py:%d: AssertionError" % (k + 1)
            assert locator in lines  # non-vacuity
            assert K.scrub_line(locator, ctx) in out, locator
    assert _SV_PAYLOAD not in "\n".join(out)
    assert K.validate_export(out, ROOTS) == []


@pytest.mark.parametrize("ctx_name", ["real", "closed"])
def test_a_binding_session_reservation_still_keeps_every_locator_and_row(ctx_name):
    """#1122 T4 (P4). Detects: the session reservation and the section
    selector competing for the same slots (a session index emitted twice, or
    a locator or row lost to the reservation), and the notice misplaced in a
    mixed block (it follows the last retained session line)."""
    lines = _session_violation_log(failures=2)
    ctx = _sv_ctx(ctx_name)
    ranges = K.pytest_session_violation_ranges(lines)
    order = K._session_admission_order(ranges)
    budget = 12
    body = budget - 2
    assert len(order) > body // 2  # non-vacuity: the reservation binds
    session, selected = K.pytest_extract_selection(
        lines, budget, K.select_failure_windows(lines, failing=True),
        K.extract_pytest_failure_sections(lines), ranges)
    assert session == set(order[:body // 2])
    assert session <= selected and len(selected) == body
    out = K.build_scrubbed_extract(
        {"pytest": lines}, ctx, {"pytest": budget},
        clusters={"pytest": K.select_failure_windows(lines, failing=True)})
    assert len(out) == budget  # label, each selected index once, one notice
    for header, diagnostic in ((_SV_ISOLATION_HEADER, _SV_ISOLATION_DIAGNOSTIC),
                               (_SV_HYGIENE_HEADER, _SV_HYGIENE_DIAGNOSTIC)):
        at = out.index(header)
        assert out[at + 1] == K.scrub_line(diagnostic, ctx), out[at:at + 2]
    for k in range(2):
        assert K.scrub_line("tests/test_f.py:%d: AssertionError" % (k + 1), ctx) in out
    for line in lines:
        if line.startswith("FAILED "):
            assert K.scrub_line(line, ctx) in out, line
    (notice,) = [line for line in out if line.startswith("[OMITTED: ")]
    assert notice == ("[OMITTED: %d lines outside the retained blocks; "
                      "full log retained at logs/pytest.log]"
                      % (len(lines) - body))
    assert out[out.index(notice) - 1] == K.scrub_line(_SV_HYGIENE_DIAGNOSTIC, ctx)
    assert _SV_PAYLOAD not in "\n".join(out)


@pytest.mark.parametrize("ctx_name", ["real", "closed"])
def test_the_scrubber_alone_never_admits_a_session_header(ctx_name):
    """Detects global header admission (R2, F1): were `scrub_line` itself to
    keep a header, every lookalike in every log would become legible, and an
    extract-equals-scrub check could not tell."""
    ctx = _sv_ctx(ctx_name)
    assert K.SESSION_VIOLATION_HEADERS == (_SV_ISOLATION_HEADER, _SV_HYGIENE_HEADER)
    for header in K.SESSION_VIOLATION_HEADERS:
        for line in (header, "\x1b[31m" + header, "\x1b[31m" + header + "\x1b[0m"):
            assert K.scrub_line(line, ctx) != header, line


_SV_SHORT_BLOCK = [_SV_ISOLATION_HEADER, _SV_ISOLATION_DIAGNOSTIC,
                   _SV_HYGIENE_HEADER, _SV_HYGIENE_DIAGNOSTIC]
_SV_LOOKALIKES = {
    # A test's captured output in a FAILURES section.
    "captured": _SV_SHORT_BLOCK + [
        "", "=" * 20 + " FAILURES " + "=" * 20, "_" * 10 + " test_c " + "_" * 10,
        "-" * 10 + " Captured stdout call " + "-" * 10,
        _SV_ISOLATION_HEADER, "  write violation: captured",
        "=" * 10 + " short test summary info " + "=" * 10,
        "FAILED tests/t.py::test_c - assert 0", "1 failed in 0.10s",
    ],
    # The per-test header (#529 S4) is a different sentence.
    "per-test": _SV_SHORT_BLOCK + [
        "", "isolation contract violated by this test (#529 S4):",
        "  write violation: per-test", "1 passed in 0.10s",
    ],
    "after-counts": _SV_SHORT_BLOCK + [
        "", "1 passed in 0.10s", _SV_ISOLATION_HEADER, _SV_HYGIENE_HEADER,
    ],
    "indented": _SV_SHORT_BLOCK + [
        "", "  " + _SV_ISOLATION_HEADER, "1 passed in 0.10s",
    ],
}


@pytest.mark.parametrize("kind", sorted(_SV_LOOKALIKES))
def test_a_session_header_lookalike_keeps_todays_scrub(kind):
    """Detects lookalike recognition: a header-looking line the finder must
    not recognise (captured output, a per-test header, text after the counts
    line, an indented header-like line outside any block) emitted legibly, in
    a log whose real block does activate the session branch."""
    lines = _SV_LOOKALIKES[kind]
    ranges = K.pytest_session_violation_ranges(lines)
    assert [(start, header) for start, _stop, header in ranges] == [(0, 0), (2, 1)]
    lookalikes = [idx for idx in range(len(_SV_SHORT_BLOCK), len(lines))
                  if "contract violated" in lines[idx] or "hygiene violated" in lines[idx]]
    assert lookalikes  # non-vacuity
    for ctx_name in ("real", "closed"):
        ctx = _sv_ctx(ctx_name)
        out, alloc = _sv_extract("pytest", lines, ctx)
        assert len(lines) <= alloc["pytest"] - 1  # the whole-fit path
        assert out[1] == _SV_ISOLATION_HEADER and out[3] == _SV_HYGIENE_HEADER
        for idx in lookalikes:
            assert out[1 + idx] == K.scrub_line(lines[idx], ctx), (idx, out[1 + idx])


def test_a_session_header_in_a_harness_log_keeps_todays_scrub():
    """Detects the session branch leaking to harness subjects: the block is
    pytest controller output, so a harness log keeps today's bytes."""
    lines = _SV_SHORT_BLOCK + ["FAIL alpha: stdout diverged"]
    for ctx_name in ("real", "closed"):
        ctx = _sv_ctx(ctx_name)
        out, _alloc = _sv_extract("alpha", lines, ctx)
        assert out == ["---- alpha ----"] + [K.scrub_line(line, ctx) for line in lines]


def test_an_sgr_wrapped_session_block_is_recognised_and_emitted_plain():
    """Detects colour blindness: `write_line(..., red=True)` opens an SGR
    sequence on the first header and resets after the last block line, and
    the block must still be found, whole, and its headers emitted plain."""
    lines = _session_violation_log(sgr=True)
    ranges = K.pytest_session_violation_ranges(lines)
    first = lines.index("\x1b[31m" + _SV_ISOLATION_HEADER)
    last = lines.index(_SV_HYGIENE_DIAGNOSTIC + "\x1b[0m")
    assert [header for _start, _stop, header in ranges] == [0, 1]
    assert ranges[0][0] == first and ranges[-1][1] == last + 1
    for ctx_name in ("real", "closed"):
        out, _alloc = _sv_extract("pytest", lines, _sv_ctx(ctx_name))
        assert _SV_ISOLATION_HEADER in out and _SV_HYGIENE_HEADER in out


@pytest.mark.parametrize("taint", [
    lambda h: "\x1b[31m" + h + " extra",
    lambda h: "\x1b]0;t\x07" + h,
    lambda h: h + "\x07",
    lambda h: "\x1b[31m" + "/Users/x " + h,
], ids=["sgr-appended-text", "osc", "bel", "private-text-in-sgr"])
def test_a_tainted_session_header_is_not_recognised(taint):
    """Detects a free field in the SGR path: only SGR parameters may be
    discarded, so appended text, an OSC or BEL control, or private text
    between SGR sequences leaves the line on the ordinary scrub."""
    for header in K.SESSION_VIOLATION_HEADERS:
        tainted = taint(header)
        lines = _SV_SHORT_BLOCK + ["", tainted, "  write violation: x",
                                   "1 passed in 0.10s"]
        ranges = K.pytest_session_violation_ranges(lines)
        assert [start for start, _stop, _header in ranges] == [0, 2], tainted
        for ctx_name in ("real", "closed"):
            ctx = _sv_ctx(ctx_name)
            out, _alloc = _sv_extract("pytest", lines, ctx)
            emitted = out[1 + lines.index(tainted)]
            assert emitted == K.scrub_line(tainted, ctx)
            assert emitted != header


def test_a_session_violation_storm_is_bounded_and_keeps_both_headers():
    """Detects an unbounded or header-losing render of a 2,000-line block, and
    an extract whose priority selection or omission count is wrong."""
    lines = _session_violation_log(storm=2000)
    block_lines = _sv_block(lines)
    assert len(block_lines) > K.PER_SUBJECT_LINE_CAP  # non-vacuity
    for max_bytes in (K.DETAIL_MAX_BYTES, 8192):
        detail = K.build_private_failure_detail(
            [("pytest", "logs/pytest.log", lines)], run_id="r1",
            max_bytes=max_bytes)
        assert _detail_size(detail) <= max_bytes
        assert _SV_ISOLATION_HEADER in detail and _SV_HYGIENE_HEADER in detail
    detail = K.build_private_failure_detail(
        [("pytest", "logs/pytest.log", lines)], run_id="r1")
    present = set(detail)
    # The 1 MiB share holds far more than 600 lines, so the cap is what binds.
    assert sum(1 for line in block_lines if line in present) == K.PER_SUBJECT_LINE_CAP
    assert _SV_ISOLATION_DIAGNOSTIC in present and _SV_HYGIENE_DIAGNOSTIC in present
    assert any(re.fullmatch(r"\[… \d+ lines omitted …\]", line) for line in detail)

    ctx = _sv_real_ctx()
    out, alloc = _sv_extract("pytest", lines, ctx)
    assert len(out) <= alloc["pytest"]
    for header, diagnostic in ((_SV_ISOLATION_HEADER, _SV_ISOLATION_DIAGNOSTIC),
                               (_SV_HYGIENE_HEADER, _SV_HYGIENE_DIAGNOSTIC)):
        at = out.index(header)
        assert out[at + 1] == K.scrub_line(diagnostic, ctx), out[at:at + 2]
    (notice,) = [line for line in out if line.startswith("[OMITTED: ")]
    omitted = int(re.match(r"\[OMITTED: (\d+) lines", notice).group(1))
    assert omitted == len(lines) - (len(out) - 2)
    after = out[out.index(notice) + 1:]
    assert not [line for line in after if _SV_STORM_RE.match(line)], after[:5]
    assert lines[-1] in after


def test_an_indented_header_inside_a_block_is_continuation_text():
    """Detects indentation stripped for recognition (#1109 review F4): a
    block's continuation line that reads like a header would start a new
    block and be emitted as a legible constant."""
    lines = [_SV_ISOLATION_HEADER, _SV_ISOLATION_DIAGNOSTIC,
             "  " + _SV_ISOLATION_HEADER, _SV_HYGIENE_HEADER,
             _SV_HYGIENE_DIAGNOSTIC, "1 passed in 0.10s"]
    assert K.pytest_session_violation_ranges(lines) == [(0, 3, 0), (3, 5, 1)]
    for ctx_name in ("real", "closed"):
        ctx = _sv_ctx(ctx_name)
        out, _alloc = _sv_extract("pytest", lines, ctx)
        assert out[1] == _SV_ISOLATION_HEADER and out[4] == _SV_HYGIENE_HEADER
        assert out[3] == K.scrub_line(lines[2], ctx) != _SV_ISOLATION_HEADER


def _sv_marker_cluster_log(*, summary):
    """An INTERNALERROR traceback directly ahead of a 62-line session block,
    so the block falls inside the traceback's marker cluster, then a long
    warnings summary. With `summary`, a short test summary adds a second,
    latest cluster that holds the counts line; without it, the counts line
    lies outside every cluster. Every line is distinct."""
    lines = ["progress %d" % i for i in range(400)]
    lines.append("INTERNALERROR> Traceback (most recent call last):")
    lines += ['INTERNALERROR>   File "/x/m%d.py", line 1, in f' % i
              for i in range(29)]
    lines += [_SV_ISOLATION_HEADER, _SV_ISOLATION_DIAGNOSTIC]
    lines += ["    frame %d" % i for i in range(58)]
    lines += [_SV_HYGIENE_HEADER, _SV_HYGIENE_DIAGNOSTIC, ""]
    lines.append("=" * 30 + " warnings summary " + "=" * 30)
    lines += ["tests/test_w.py::test_w[%d]" % i for i in range(1500)]
    if summary:
        lines.append("=" * 25 + " short test summary info " + "=" * 25)
        lines += ["FAILED tests/test_f.py::test_f%d - AssertionError" % k
                  for k in range(2)]
        lines.append("2 failed, " + _SV_COUNTS)
    else:
        lines.append(_SV_COUNTS)
    return lines


@pytest.mark.parametrize("summary", [False, True],
                         ids=["one-cluster", "two-clusters"])
def test_the_session_reservation_never_pays_for_a_cluster_line_twice(
        monkeypatch, summary):
    """Detects session-branch budget waste (#1109 review F1, F2): session or
    counts lines inside a marker cluster's slice are paid for twice, so an
    INTERNALERROR traceback beside a large block, the earliest cluster, or the
    reserved counts line outside every cluster is dropped from the extract.
    The selection is the subject, so `scrub_line` is the identity here."""
    monkeypatch.setattr(K, "scrub_line", lambda line, ctx: line)
    lines = _sv_marker_cluster_log(summary=summary)
    windows = K.select_failure_windows(lines, failing=True)
    ranges = K.pytest_session_violation_ranges(lines)
    first, last = ranges[0][0], ranges[-1][1] - 1
    # Non-vacuity: the block lies inside the first cluster, and the counts
    # line lies inside the latest cluster only when there is a summary.
    assert windows[0]["start"] < first and last < windows[0]["end"]
    assert (windows[-1]["end"] == len(lines) - 1) is summary
    out, alloc = _sv_extract("pytest", lines, K.ScrubContext(roots=ROOTS))
    assert len(out) == len(set(out)) == alloc["pytest"]  # nothing wasted or repeated
    for line in lines[first:last + 1] + [lines[-1]]:
        assert line in out, line
    for line in lines:
        if line.startswith("INTERNALERROR"):
            assert line in out, line
    if summary:
        for window in windows:
            for idx in range(window["start"], window["end"] + 1):
                assert lines[idx] in out, (idx, lines[idx])
    (notice,) = [line for line in out if line.startswith("[OMITTED: ")]
    omitted = int(re.match(r"\[OMITTED: (\d+) lines", notice).group(1))
    assert omitted == len(lines) - (len(out) - 2)


def _sv_three_failure_log(*, warn):
    """1,200 lines: `FAIL` at 100, 500 and 900, the two-line isolation block
    at 1,150-1,151, the counts line at 1,199, no FAILURES section; `warn`
    adds a `WARN:` at 1,145. Every line is distinct."""
    lines = _numbered_log(1200)
    for idx in (100, 500, 900):
        lines[idx] = f"FAIL: case {idx}"
    lines[1150] = _SV_ISOLATION_HEADER
    lines[1151] = _SV_ISOLATION_DIAGNOSTIC
    lines[1199] = _SV_COUNTS
    if warn:
        lines[1145] = "WARN: case 1145"
    return lines


@pytest.mark.parametrize("warn,expected", [
    (False, [1150, 1151, "R1", *range(60, 258), *range(460, 658), 900,
             *range(903, 1101), 1199]),
    (True, [1150, 1151, "R1", *range(60, 258), *range(460, 658),
            *range(860, 1059), 1199]),
], ids=["three-failures", "zero-share-last-warning"])
def test_the_session_block_shares_its_rest_among_every_cluster(
        monkeypatch, warn, expected):
    """#1128 T6 (A5, A7). Detects: the #1109 session block's marker path
    dropping a middle failure cluster (`main` emits 487 lines without the
    middle `FAIL`), the latest cluster's suffix dropping its only failure,
    and a zero-share record emitting a line past the allocation. Compared by
    source index, because filler lines may scrub alike."""
    lines = _sv_three_failure_log(warn=warn)
    ctx = _ctx()
    _assert_identifiable_markers(lines, (100, 500, 900), "hard", ctx)
    if warn:
        _assert_identifiable_markers(lines, (1145,), "supplemental", ctx)
    index_of = {line: idx for idx, line in enumerate(lines)}
    assert len(index_of) == len(lines)  # every line distinct
    # The selection is the subject: with an identity scrubber every emitted
    # line names its source index (headers are emitted as their constants,
    # which equal the raw lines here).
    monkeypatch.setattr(K, "scrub_line", lambda line, ctx: line)
    out, alloc = _sv_extract("pytest", lines, ctx)
    assert alloc["pytest"] == 600 and len(out) == 600
    assert out[0] == "---- pytest ----"
    notice = ("[OMITTED: 602 lines outside the retained blocks; "
              "full log retained at logs/pytest.log]")
    picked = ["R1" if line == notice else index_of[line] for line in out[1:]]
    assert picked == expected
    indices = [idx for idx in picked if idx != "R1"]
    assert len(indices) == len(set(indices))
    if warn:
        assert 1145 not in indices


def _sv_two_merged_log():
    """2,000 lines: `WARN:` at 100 and 800 with `FAIL` at 300 and 1,000, a
    third `FAIL` at 1,500, the two-line isolation block at 1,950-1,951, the
    counts line at 1,999, no FAILURES section. Every line is distinct."""
    lines = _marker_log(2000, hard=(300, 1000, 1500), supplemental=(100, 800))
    lines[1950] = _SV_ISOLATION_HEADER
    lines[1951] = _SV_ISOLATION_DIAGNOSTIC
    lines[1999] = _SV_COUNTS
    return lines


@pytest.mark.parametrize("budget,expected", [
    (None, [1950, 1951, ("R1", 1402), *range(260, 458), *range(960, 1158),
            1500, *range(1503, 1701), 1999]),
    (900, [1950, 1951, ("R1", 1102), *range(174, 501), *range(874, 1201),
           *range(1460, 1701), 1999]),
], ids=["bridge-demand", "clamped-at-900"])
def test_the_session_blocks_earlier_records_take_their_anchored_cut(
        monkeypatch, budget, expected):
    """#1128 T6, non-last records. Detects: a session-block record that is
    not the last in log order cut from its opening (losing the `FAIL` its
    WARN-opened window is hard for), or its anchored cut not clamped to its
    eligible lines (running out of the record and returning fewer lines than
    its share). The records are (60,500), (760,1200) and (1460,1700), all
    hard, 441, 441 and 241 eligible lines. On the bridge's demand (allocation
    600, body 598) the two session lines and the counts line leave 595, so
    the shares are 198, 198 and 199 (spec 5.4): the first two keep the 40
    lines before their `FAIL` and the `FAIL` onwards, `[260,458)` and
    `[960,1158)`; the last keeps its `FAIL` and its last 198 eligible lines,
    1,500 and `[1503,1701)`; R1(1,402). At allocation 900 the rest is 895,
    so the shares are 327, 327 and 241: the last record is whole, and the
    other two cuts start at `size - share = 114` rather than at the anchor's
    context (200), `[174,501)` and `[874,1201)`; R1(1,102)."""
    lines = _sv_two_merged_log()
    ctx = _ctx()
    _assert_identifiable_markers(lines, (300, 1000, 1500), "hard", ctx)
    index_of = {line: idx for idx, line in enumerate(lines)}
    assert len(index_of) == len(lines)  # every line distinct
    monkeypatch.setattr(K, "scrub_line", lambda line, ctx: line)
    if budget is None:
        out, alloc = _sv_extract("pytest", lines, ctx)
        budget = alloc["pytest"]
        assert budget == 600
    else:
        windows = K.subject_failure_windows("pytest", lines)[0]
        out = K.build_scrubbed_extract(
            {"pytest": lines}, ctx, {"pytest": budget},
            clusters={"pytest": windows})
    assert [(w["start"], w["end"], w["kind"]) for w in
            K.subject_failure_windows("pytest", lines)[0]] == [
        (60, 500, "hard"), (760, 1200, "hard"), (1460, 1700, "hard")]
    assert out[0] == "---- pytest ----" and len(out) == budget
    picked = []
    for line in out[1:]:
        found = re.match(r"\[OMITTED: (\d+) lines outside the retained blocks; "
                         r"full log retained at logs/pytest\.log\]$", line)
        picked.append(("R1", int(found.group(1))) if found else index_of[line])
    assert picked == expected
    for idx in (300, 1000, 1500):
        assert idx in picked, idx


def _sv_long_block_log(total, header, stop):
    """`line {i}` filler with a recognised isolation block from `header` to
    `stop` (exclusive): the header, its diagnostic, then distinct indented
    continuation lines."""
    lines = _numbered_log(total)
    lines[header] = _SV_ISOLATION_HEADER
    lines[header + 1] = _SV_ISOLATION_DIAGNOSTIC
    for idx in range(header + 2, stop):
        lines[idx] = f"  continuation {idx}"
    return lines


@pytest.mark.parametrize("path", ["marker", "marker-less"])
def test_the_session_block_spends_unused_allocation_on_session_lines(
        monkeypatch, path):
    """#1128 F6, the session spill (spec 5.4). Detects: allocation left unused
    beside omitted session-violation lines, because the #1109 reservation
    takes at most half the body and the rest cannot hold session lines.

    `marker`: 1,000 lines, `FAIL` at 400 (window (360,600), 241 lines), the
    block at 430-579 (150 lines) inside it and the counts line at 999. The
    bridge's demand is 243 (body 241): the reservation takes 120 session
    lines, the rest the window's 91 non-session lines and the counts line,
    92, so 29 slots remain and go to the next session lines in admission
    order, 550-578: the block is the label, `[430,579)`, R1(759), `[360,430)`,
    `[580,601)` and 999, 243 lines, only line 579 omitted. Unchanged code
    emits 214 lines with 30 session lines omitted.

    `marker-less`: 300 lines, the block at 40-289 (250 lines), no cluster,
    allocation 150 (body 148): the reservation takes 74, the log's 50
    non-session lines all fit the rest of 74, so 24 slots go to 114-137: the
    label, `[40,138)`, R1(152), `[0,40)`, `[290,300)`, 150 lines."""
    if path == "marker":
        lines = _sv_long_block_log(1000, 430, 580)
        lines[400] = "FAIL: case 400"
        lines[999] = _SV_COUNTS
        ranges = [(360, 430), (580, 601), (999, 1000)]
        session, omitted, budget = (430, 579), 759, 243
    else:
        lines = _sv_long_block_log(300, 40, 290)
        ranges = [(0, 40), (290, 300)]
        session, omitted, budget = (40, 138), 152, 150
    ctx = _ctx()
    index_of = {line: idx for idx, line in enumerate(lines)}
    assert len(index_of) == len(lines)  # every line distinct
    block_start = lines.index(_SV_ISOLATION_HEADER)
    assert [r[:2] for r in K.pytest_session_violation_ranges(lines)] == [
        (block_start, 580 if path == "marker" else 290)]
    monkeypatch.setattr(K, "scrub_line", lambda line, ctx: line)
    if path == "marker":
        out, alloc = _sv_extract("pytest", lines, ctx)
        assert alloc["pytest"] == budget
    else:
        out = K.build_scrubbed_extract({"pytest": lines}, ctx, {"pytest": budget})
    assert len(out) == budget
    notice = ("[OMITTED: %d lines outside the retained blocks; "
              "full log retained at logs/pytest.log]" % omitted)
    expected = (["---- pytest ----"] + lines[session[0]:session[1]] + [notice]
                + [line for lo, hi in ranges for line in lines[lo:hi]])
    assert out == expected


def test_the_section_path_spends_unused_allocation_on_session_lines(monkeypatch):
    """#1128 F6, the section path's session spill (spec 5.5). Detects: a
    pytest block with parsed failing sections leaving slots unused after its
    window phase while session-violation lines are omitted.

    481 lines: `FAIL` at 300, the block at 310-459 (150 lines), one failing
    section, the short summary and the counts line at 480, so one window
    (260,480) of 221 lines covers the block and every section line, and the
    bridge's demand is 223 (body 221). The reservation takes 110 session
    lines; the window's 71 other lines all fit the remaining 111 slots, so 40
    remain and go to the next session lines in admission order, 420-459.
    Every line of the window is then retained: the label, `[260,460)`, R1(260)
    after the last session line, `[460,481)`, 223 lines. Unchanged code emits
    183 lines, R1(300), with 40 session lines omitted."""
    lines = _sv_long_block_log(470, 310, 460)
    lines[300] = "FAIL: case 300"
    lines += [
        "=" * 30 + " FAILURES " + "=" * 30,
        "_" * 20 + " test_f0 " + "_" * 20,
        "",
        "    def test_f0():",
        ">       assert False",
        "E   AssertionError: decisive 0",
        "",
        "tests/test_f.py:1: AssertionError",
        "=" * 25 + " short test summary info " + "=" * 25,
        "FAILED tests/test_f.py::test_f0 - AssertionError: decisive 0",
        "1 failed, " + _SV_COUNTS,
    ]
    assert len(lines) == 481
    assert K.extract_pytest_failure_sections(lines)["sections"]
    assert [r[:2] for r in K.pytest_session_violation_ranges(lines)] == [(310, 460)]
    windows = K.subject_failure_windows("pytest", lines)[0]
    assert [(w["start"], w["end"]) for w in windows] == [(260, 480)]
    monkeypatch.setattr(K, "scrub_line", lambda line, ctx: line)
    out, alloc = _sv_extract("pytest", lines, _ctx())
    assert alloc["pytest"] == 223 and len(out) == 223
    notice = ("[OMITTED: 260 lines outside the retained blocks; "
              "full log retained at logs/pytest.log]")
    assert out == ["---- pytest ----"] + lines[260:460] + [notice] + lines[460:481]
