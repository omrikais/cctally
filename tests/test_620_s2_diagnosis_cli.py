"""#620 S2 — `cctally explain`, the wire adapter and the canonical projection.

`diagnosis_to_wire` is the ONE serializer both surfaces use, so the tests
here bind the wire shape, the privacy behaviour and the exit taxonomy in one
place rather than once per surface.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys

import pytest

from conftest import load_script, redirect_paths
from test_620_s2_diagnosis_sources import (
    WINDOW_END,
    WINDOW_START,
    _drop_codex_entries,
    _seed_claude,
    _seed_claude_blocks,
    _seed_codex,
    _seed_codex_windows,
)


UTC = dt.timezone.utc
_REPO = pathlib.Path(__file__).resolve().parent.parent
_BIN = _REPO / "bin" / "cctally"


def _diag():
    return load_script()["_cctally_diagnosis"]


class _Run:
    def __init__(self, completed):
        self.exit_code = completed.returncode
        self.stdout = completed.stdout
        self.stderr = completed.stderr

    @property
    def json(self):
        return json.loads(self.stdout)


def _run_cli(argv, *, home, as_of=WINDOW_END):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["CCTALLY_AS_OF"] = as_of.isoformat().replace("+00:00", "Z")
    env["CCTALLY_DISABLE_DEV_AUTODETECT"] = "1"
    env["CCTALLY_DATA_DIR"] = str(home / ".local" / "share" / "cctally")
    env["TZ"] = "Etc/UTC"
    env.pop("CLAUDE_CONFIG_DIR", None)
    return _Run(subprocess.run(
        [sys.executable, str(_BIN), *argv],
        capture_output=True, text=True, env=env,
    ))


_WINDOW_FLAGS = ["--window",
                 f"{WINDOW_START.date().isoformat()}..{WINDOW_END.date().isoformat()}"]


@pytest.fixture
def rich_home(tmp_path, monkeypatch):
    """A store with a dominant model, project, session and block."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns, models=(("claude-opus-4-20250514", 50),
                             ("claude-haiku-4-20250514", 10)))
    _seed_claude_blocks(ns)
    return tmp_path


@pytest.fixture
def both_providers_home(tmp_path, monkeypatch):
    """A store both providers can be diagnosed from.

    The next-step template of a class is rendered with the provider's own
    name, and the two providers do not accept the same flags, so a
    Claude-only fixture can only ever check half of the generated commands.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    # Spread across the seeded five-hour blocks and quota windows rather than
    # bunched into the first of each, so `five_hour_bursts` shapes more than
    # one subject and reports a contributor on BOTH providers. That class is
    # the only one whose next step is a per-subject override rather than the
    # registry template, and the two override forms differ by provider, so a
    # fixture that never reaches it leaves both of them unparsed.
    _seed_claude(ns, models=(("claude-opus-4-20250514", 50),
                             ("claude-haiku-4-20250514", 10)),
                 interval_minutes=20)
    _seed_claude_blocks(ns)
    _seed_codex(ns, rows=(
        [("gpt-5", 10 + index, "root-a") for index in range(10)]
        + [("gpt-5.3-codex", 310 + index, "root-a") for index in range(50)]
    ))
    _seed_codex_windows(ns, windows=[("root-a", "codex_standard", 0, 300),
                                     ("root-a", "codex_standard", 300, 600)])
    return tmp_path


@pytest.fixture
def unreadable_codex_home(tmp_path, monkeypatch):
    """A readable Claude store beside a Codex store that cannot be read.

    Dropping `codex_session_entries` is the shape an older `cache.db` has, and
    is the one condition that produces `provider_unavailable` rather than an
    empty-but-readable Codex population.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns, models=(("claude-opus-4-20250514", 50),
                             ("claude-haiku-4-20250514", 10)))
    _seed_claude_blocks(ns)
    _drop_codex_entries(ns)
    return tmp_path


@pytest.fixture
def empty_home(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    ns["open_db"]().close()
    return tmp_path


# --- the exit taxonomy --------------------------------------------------

def test_healthy_report_exits_0(rich_home):
    run = _run_cli(["explain", "--json", *_WINDOW_FLAGS], home=rich_home)
    assert run.exit_code == 0, run.stderr


def test_a_malformed_window_exits_2(rich_home):
    run = _run_cli(["explain", "--window", "nonsense"], home=rich_home)
    assert run.exit_code == 2, run.stdout


def test_one_unreadable_provider_beside_one_that_answers_exits_0(
        unreadable_codex_home):
    """Under `--source all` a provider that answered makes this a report
    rather than a failure, whatever the other provider could not read.

    The Codex store must genuinely be UNREADABLE. `open_cache_db()` creates
    `codex_session_entries` unconditionally, so a store seeded only with
    Claude rows still answers for Codex — with zero rows, withheld as
    `insufficient_population`. This test then passed because Claude found a
    contributor, and never exercised the predicate's second half at all. The
    body is asserted for the typed cause so it cannot pass that way again.
    """
    run = _run_cli(["explain", "--json", "--source", "all", *_WINDOW_FLAGS],
                   home=unreadable_codex_home)
    assert run.exit_code == 0, run.stderr
    by_source = {r["source"]: r for r in run.json["results"]}
    assert by_source["codex"]["code"] == "provider_unavailable"
    assert by_source["claude"]["verdict"] == "contributor_detected"


def _corrupt_store(home, name):
    path = home / ".local" / "share" / "cctally" / name
    for suffix in ("-wal", "-shm", "-journal"):
        pathlib.Path(f"{path}{suffix}").unlink(missing_ok=True)
    path.write_bytes(b"not a database " * 512)


def _class_codes(result):
    return {c["contributorClass"]: (c["verdict"], c.get("code"))
            for c in result["classes"]}


def test_a_corrupt_stats_store_withholds_only_the_facts_it_holds(rich_home):
    """Accuracy (#787 / #861 parity with base): a corrupt stats.db withholds
    the stats-derived facts (native blocks, the store horizon) through each
    reader's own handler, and the cache-derived accounting still answers at
    exit 0. Refusing the store as a whole-provider `provider_unavailable`
    at exit 3 withheld a denominator that base reported."""
    _corrupt_store(rich_home, "stats.db")
    run = _run_cli(["explain", "--json", *_WINDOW_FLAGS], home=rich_home)
    assert run.exit_code == 0, (run.exit_code, run.stdout, run.stderr)
    claude = run.json["results"][0]
    assert claude["code"] != "provider_unavailable", claude
    usd = claude["denominator"]["usd"]
    assert usd["state"] == "available", usd
    assert not usd.get("qualifications"), usd
    assert all(code != "provider_unavailable"
               for _verdict, code in _class_codes(claude).values()), claude

    # `--source all`: the Claude half is the same answer, and the Codex half
    # (whose quota gate fails closed on corruption) is withheld with the
    # store's sentence instead of crashing the command at exit 1.
    both = _run_cli(["explain", "--json", "--source", "all", *_WINDOW_FLAGS],
                    home=rich_home)
    assert both.exit_code != 1, (both.stdout, both.stderr)
    by_source = {r["source"]: r for r in both.json["results"]}
    assert _class_codes(by_source["claude"]) == _class_codes(claude)
    codex = by_source["codex"]
    assert codex["code"] == "provider_unavailable", codex
    assert codex["denominator"]["usd"]["qualifications"] == [
        "stats store could not be opened read-only: file is not a database"]
    measured = any(c["verdict"] in ("contributor", "no_contributor")
                   for c in by_source["claude"]["classes"])
    assert both.exit_code == (0 if measured else 3), both.stderr


def test_an_unresolvable_account_is_exit_2_even_without_a_registry(tmp_path):
    """Selector validation is exit 2, and a ref that cannot be resolved is
    unresolvable whatever the reason. On a machine with no stats.db the
    read-only open failed first and the selector error became exit 3."""
    (tmp_path / ".local" / "share" / "cctally").mkdir(parents=True)
    run = _run_cli(["explain", "--account", "nobody", *_WINDOW_FLAGS],
                   home=tmp_path)
    assert run.exit_code == 2, (run.stdout, run.stderr)
    assert "--account" in run.stderr


# --- the terminal surface -----------------------------------------------

def test_an_absent_coverage_dimension_is_never_rendered_as_a_zero(rich_home,
                                                                  monkeypatch):
    """Absence is "not measured"; zero is a measurement.

    A dimension the adapter could not measure is `None`, and a row that
    printed `identity coverage 0%` for it would state a measurement nobody
    made — the repository's Class A failure.
    """
    ns = load_script()
    diagnosis = ns["_cctally_diagnosis"]
    kernel = ns["_load_sibling"]("_lib_diagnosis")
    population = kernel.PopulationCoverage(
        requested_start="2026-08-10T00:00:00Z",
        requested_end="2026-08-17T00:00:00Z",
        usd_coverage=1.0, support_units=None,
    )
    phrase = diagnosis._coverage_phrase(population)
    assert phrase == "support not measured, cost coverage 100%"
    assert "identity coverage" not in phrase
    # A word boundary: `cost coverage 100%` contains the substring `0%`, and a
    # bare `in` check would pass straight over a real `0%`.
    assert re.search(r"\b0%", phrase) is None, phrase


def _population(**over):
    kernel = load_script()["_load_sibling"]("_lib_diagnosis")
    fields = {"requested_start": "2026-08-10T00:00:00Z",
              "requested_end": "2026-08-17T00:00:00Z"}
    fields.update(over)
    return kernel.PopulationCoverage(**fields)


def test_a_coverage_percentage_rounds_the_way_the_client_rounds_it():
    """One published number must not print two different percentages.

    Python's format spec rounds a tie to even and JavaScript's `toFixed`
    rounds a tie away from zero, so an `identityCoverage` of exactly 0.125 —
    five of forty attributed entries resolving an identity — printed `12%` in
    the terminal and `13%` in the modal. Half-up is what a reader expects and
    it is what the client already does, so the terminal moved.
    """
    diagnosis = _diag()
    phrase = diagnosis._coverage_phrase(
        _population(identity_coverage=0.125, usd_coverage=0.625,
                    support_units=40))
    assert "identity coverage 13%" in phrase, phrase
    assert "cost coverage 63%" in phrase, phrase


def test_a_single_support_unit_is_stated_in_the_singular():
    """The client already wrote `support 1 unit`; the terminal wrote
    `support 1 units`, which is the same fact in two spellings."""
    diagnosis = _diag()
    assert (diagnosis._support_phrase(_population(support_units=1))
            == "support 1 unit")
    assert (diagnosis._support_phrase(_population(support_units=2))
            == "support 2 units")


# --- privacy ------------------------------------------------------------

def _rows(payload):
    return [row for result in payload["results"]
            for row in result["contributors"]]


def _session_keys(payload):
    return sorted(r["subjectKey"] for r in _rows(payload)
                  if r["subjectKind"] == "session")


def test_projects_are_aliased_by_default_and_sessions_in_every_mode(rich_home):
    plain = _run_cli(["explain", "--json", *_WINDOW_FLAGS], home=rich_home).json
    revealed = _run_cli(["explain", "--json", "--reveal-projects",
                         *_WINDOW_FLAGS], home=rich_home).json
    assert "/repo/" not in json.dumps(plain)
    assert "/repo/" not in json.dumps(revealed)     # labels, never paths
    assert _session_keys(plain) == _session_keys(revealed)   # opaque both ways


def test_reveal_projects_widens_the_label_and_not_the_key(rich_home):
    revealed = _run_cli(["explain", "--json", "--reveal-projects",
                         *_WINDOW_FLAGS], home=rich_home).json
    project_rows = [r for result in revealed["results"]
                    for cls in result["classes"] for r in cls["rows"]
                    if r["subjectKind"] == "project"]
    for row in project_rows:
        assert row["subjectKey"].startswith("project-")
        assert "/" not in row["subjectLabel"]


# --- next steps ---------------------------------------------------------

def _parse_next_step(parser, command):
    """Parse one generated next step with the REAL CLI parser.

    Returns the parsed namespace, or fails the calling test naming the
    command and what the parser said about it. `--help` cannot stand in for
    this: argparse fires the help action the moment it reaches it and exits
    0, before the unrecognized-argument check runs, so `cctally daily
    --source claude --help` exits 0 on a `daily` parser that has no
    `--source` at all.
    """
    argv = shlex.split(command)
    assert argv[0] == "cctally", command
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            namespace, unrecognized = parser.parse_known_args(argv[1:])
    except SystemExit as exc:  # pragma: no cover - only on a rejected command
        pytest.fail(f"{command!r}: the CLI refused it (exit {exc.code}): "
                    f"{stderr.getvalue().strip()}")
    assert not unrecognized, (
        f"{command!r}: the CLI does not accept {unrecognized}")
    return namespace


def test_every_generated_next_step_is_accepted_by_the_cli_it_names(
        both_providers_home):
    """A next step the CLI rejects is not navigation, it is a dead end.

    Parse-level rather than executed: the question is whether the command
    names a real subcommand with flags that subcommand really takes, not what
    running it prints.
    """
    payload = _run_cli(["explain", "--json", "--source", "all",
                        *_WINDOW_FLAGS], home=both_providers_home).json
    commands = sorted({row["nextStep"] for row in _rows(payload)})
    assert commands, "the fixture produced no reported contributor at all"
    # What this run actually reached, stated rather than assumed. The
    # `five_hour_bursts` next step is a per-subject override rather than the
    # registry template — and a DIFFERENT override per provider — so it is the
    # one form the exhaustive registry test below cannot see. A fixture that
    # stopped reaching it would leave both overrides unparsed and this test
    # would narrow in silence.
    reached = {(result["source"], row["contributorClass"])
               for result in payload["results"]
               for row in result["contributors"]}
    assert ("claude", "five_hour_bursts") in reached, sorted(reached)
    assert ("codex", "five_hour_bursts") in reached, sorted(reached)
    parser = load_script()["build_parser"]()
    for command in commands:
        _parse_next_step(parser, command)
        _assert_shell_safe(command)


def _assert_shell_safe(command):
    """A next step is text a person is told to paste into a shell.

    `shlex.join(shlex.split(cmd)) == cmd` holds exactly when every token
    survives the shell unquoted. The five-hour template rendered
    `--block-start claude|standard|<iso>`, whose unquoted `|` a shell reads as
    a pipe, so the pasted line ran two commands instead of one.
    """
    assert shlex.join(shlex.split(command)) == command, (
        f"{command!r}: a shell would re-interpret this")


def test_no_registry_next_step_template_interpolates_a_subject_key():
    """The rule, rather than a list of the keys that happen to be safe today.

    A subject key is store data — a model name, a git root, a conversation
    key, a composite block key — and none of it is guaranteed free of
    characters a shell interprets. A class whose next step must name its
    subject carries a per-subject override built by the same code that built
    the subject, which is the only place the safe form is known.
    """
    kernel = load_script()["_load_sibling"]("_lib_diagnosis")
    for spec in kernel.CONTRIBUTOR_REGISTRY:
        template = spec.next_step_template or ""
        assert "{subject_key}" not in template, spec.kind
        assert "{subject_label}" not in template, spec.kind


def test_a_next_step_reproduces_the_diagnosis_own_accounting(
        both_providers_home):
    """D4: a next step must not contradict the evidence it navigates from.

    `explain` reprices every Claude accounting entry at read time, but
    `cctally daily` and `cctally session` default to `-m auto`, which returns
    a non-null stored `session_entries.cost_usd_raw` verbatim. On a store
    holding stored costs, following the next step then shows different
    dollars from the figure that sent the reader there.
    """
    payload = _run_cli(["explain", "--json", "--source", "all",
                        *_WINDOW_FLAGS], home=both_providers_home).json
    commands = sorted({row["nextStep"] for row in _rows(payload)})
    assert commands
    parser = load_script()["build_parser"]()
    checked = 0
    for command in commands:
        namespace = _parse_next_step(parser, command)
        # `mode` exists on the namespace only when the target subcommand
        # registered `-m/--mode`. Where it exists it must be pinned; where it
        # does not, there is no divergence to close.
        if hasattr(namespace, "mode"):
            assert namespace.mode == "calculate", command
            checked += 1
    assert checked, "no generated next step targets a mode-accepting command"


# --- the canonical projection ------------------------------------------

def test_the_projection_names_its_exclusions(rich_home):
    d = _diag()
    assert "measuredAt" in d.CANONICAL_EXCLUDED_PATHS


# --- registration -------------------------------------------------------

def test_explain_is_registered_as_a_top_level_command():
    ns = load_script()
    parser_mod = ns["_cctally_parser"]
    names = [reg.name for reg in parser_mod._REGISTRATION]
    assert "explain" in names


def test_the_wrapper_exists_and_is_executable():
    wrapper = _REPO / "bin" / "cctally-explain"
    assert wrapper.exists()
    assert os.access(wrapper, os.X_OK)


def test_source_all_renders_one_section_per_provider(rich_home):
    payload = _run_cli(["explain", "--json", "--source", "all",
                        *_WINDOW_FLAGS], home=rich_home).json
    # #1144 S1 §6.11.2: an absent Antigravity leg is a third result that
    # changes neither the legacy verdict nor the class counts.
    assert [r["source"] for r in payload["results"]] == [
        "claude", "codex", "antigravity"]
    assert len({r["denominator"]["source"] for r in payload["results"]}) == 3
    assert payload["results"][2]["code"] == "antigravity_store_absent"
    assert payload["applicableClassCount"] == sum(
        r["applicableClassCount"] for r in payload["results"][:2])


# --- the oracle is independent -----------------------------------------

def test_oracle_manifest_is_not_produced_by_diagnosis_code():
    """A gate that clones its result to build its baseline is an arithmetic
    identity: it would pass over any diagnosis at all."""
    src = (_REPO / "bin" / "build-explain-fixtures.py").read_text()
    for banned in ("_lib_diagnosis", "_cctally_diagnosis"):
        assert f"import {banned}" not in src, f"oracle must not import {banned}"
        assert f"from {banned}" not in src, f"oracle must not import {banned}"


def test_the_builder_restates_the_classification_rule_rather_than_reading_it():
    src = (_REPO / "bin" / "build-explain-fixtures.py").read_text()
    assert "ORACLE_SHARE_FLOOR = 0.20" in src
    assert "ORACLE_MIN_PRICED_ENTRIES = 20" in src


def test_every_explain_golden_is_non_empty_and_committed():
    """#625 records seven harnesses reporting PASS when a first-run golden
    write failed, so the bytes are checked rather than the run trusted."""
    import subprocess

    fixtures = _REPO / "tests" / "fixtures" / "explain"
    goldens = sorted(fixtures.glob("*/golden-*.txt"))
    assert len(goldens) >= 30, [str(g) for g in goldens]
    for golden in goldens:
        assert golden.stat().st_size > 100, golden
    tracked = subprocess.run(
        ["git", "-C", str(_REPO), "ls-files", "tests/fixtures/explain"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    for golden in goldens:
        rel = golden.relative_to(_REPO).as_posix()
        assert rel in tracked, f"{rel} is not committed"


def test_every_explain_scenario_has_an_input_env():
    fixtures = _REPO / "tests" / "fixtures" / "explain"
    scenarios = sorted(p for p in fixtures.iterdir() if p.is_dir())
    assert len(scenarios) >= 15
    for scenario in scenarios:
        assert (scenario / "input.env").is_file(), scenario
        assert (scenario / "golden-terminal.txt").is_file(), scenario
        assert (scenario / "golden-json.txt").is_file(), scenario


# --- the denominator is an EvidenceField --------------------------------

@pytest.fixture
def unpriceable_home(tmp_path, monkeypatch):
    """A population nothing in the embedded table can price."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns, models=(("claude-from-the-future", 40),))
    _seed_claude_blocks(ns)
    return tmp_path


def test_a_withheld_denominator_prints_its_cause_not_a_dollar_figure(
        unpriceable_home):
    """`$0.00 of locally retained cost` above four classes withheld as
    `pricing_unavailable` states a figure the data does not support: the true
    retained cost there is unknown, not zero."""
    run = _run_cli(["explain", *_WINDOW_FLAGS], home=unpriceable_home)
    assert run.exit_code == 0, run.stderr
    denominator_line = next(
        line for line in run.stdout.splitlines()
        if line.startswith("Denominator ")
    )
    assert "pricing_unavailable" in denominator_line
    assert "$0.00" not in denominator_line


# --- the exit taxonomy for establishment failures -----------------------

def _explain_raising(monkeypatch, code):
    """Drive the real `cmd_explain` with the adapter raising one code."""
    ns = load_script()
    diagnosis = ns["_cctally_diagnosis"]
    sources = ns["_load_sibling"]("_cctally_diagnosis_sources")

    def _raise(*_args, **_kwargs):
        raise ns["_lib_diagnosis"].EstablishmentFailure(code, "injected")

    monkeypatch.setattr(sources, "build_diagnosis", _raise)
    return diagnosis, ns


@pytest.mark.parametrize("code", [
                                  "store_unavailable"])
def test_every_establishment_failure_exits_3(code, rich_home, monkeypatch,
                                             capsys):
    """An `EstablishmentFailure` is ALWAYS exit 3. Argument-shaped validation
    stays exit 2 and fails at argument-parse time, never by becoming an
    establishment failure."""
    monkeypatch.setenv("HOME", str(rich_home))
    monkeypatch.setenv("CCTALLY_DATA_DIR",
                       str(rich_home / ".local" / "share" / "cctally"))
    monkeypatch.setenv("CCTALLY_AS_OF",
                       WINDOW_END.isoformat().replace("+00:00", "Z"))
    diagnosis, ns = _explain_raising(monkeypatch, code)

    class _Args:
        source = "claude"
        account = None
        window = (f"{WINDOW_START.date().isoformat()}.."
                  f"{WINDOW_END.date().isoformat()}")
        speed = None
        emit_json = False
        json = False
        reveal_projects = False
        tz = None

    assert diagnosis.cmd_explain(_Args()) == 3
    captured = capsys.readouterr()
    assert code in captured.err


@pytest.mark.parametrize(("state", "exit_code", "says"), [
    # Refused stats states the CLI's owner startup does not resolve: a live
    # repair, and a version-ahead index the startup defers to the epoch
    # worker (today's deferral message, exit 3).
    ("maintenance", 3, "anchor could not be read"),
])
def test_a_refused_stats_store_under_the_window_anchor_exits_3(
        empty_home, state, exit_code, says):
    """R32-3 / R32-V4 (#787 / #861 revisions 32-33): a stats.db that exists
    but cannot be read is an unavailable store (exit 3, `store_unavailable`,
    the anchor named as the failed read), never "no subscription-week anchor
    available" (exit 2), which tells the user to record usage while the
    store is refused. Detects the anchor helper's swallowed open failure on
    the explain path."""
    data = empty_home / ".local" / "share" / "cctally"
    stats = data / "stats.db"
    held = None
    if state == "unhealable_ahead":
        conn = sqlite3.connect(stats)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.execute(f"PRAGMA user_version = {version + 1}")
        conn.commit()
        conn.close()
        journal = data / "journal"
        if journal.exists():
            shutil.rmtree(journal)
    elif state == "maintenance":
        held = subprocess.Popen([sys.executable, "-c",
                                 "import time; time.sleep(120)"])
        (data / "stats.db.repairing").write_text(str(held.pid))
    elif state == "absent":
        stats.unlink()
    try:
        run = _run_cli(["explain", "--window", "this-week"], home=empty_home)
    finally:
        if held is not None:
            held.kill()
            held.wait()
    assert run.exit_code == exit_code, (run.exit_code, run.stdout, run.stderr)
    assert says in run.stderr, run.stderr
    if exit_code == 3:
        assert "no subscription-week anchor" not in run.stderr, run.stderr


@pytest.mark.parametrize("refusal", [
    None,
])
def test_a_store_failure_under_the_window_anchor_is_not_a_selector_error(
        rich_home, monkeypatch, capsys, refusal):
    """Exit 2 means the user wrote the selector wrong.

    `_resolve_window` reaches stats.db through the ordinary opener for any
    token that needs the week anchor, so a malformed or locked store raises
    here. Reporting that as `explain: <sqlite message>` and exit 2 tells the
    user to fix a `--window` token that was never wrong, and hides an
    infrastructure failure inside the argument taxonomy.

    A query-layer refusal (``refusal``) also reaches it since R32-3; its
    internal reason, path or errno text printed on stderr (Q-W1) is what the
    refusal cases detect.
    """
    import sqlite3

    ns = load_script()
    diagnosis = ns["_cctally_diagnosis"]
    dk = ns["_load_sibling"]("_lib_diff_kernel")
    import _cctally_store_access as store_access

    def _raise(*_a, **_kw):
        if refusal is not None:
            raise store_access._unavailable("stats", *refusal)
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(dk, "_diff_resolve_anchor", _raise)
    monkeypatch.setenv("HOME", str(rich_home))
    monkeypatch.setenv("CCTALLY_DATA_DIR",
                       str(rich_home / ".local" / "share" / "cctally"))
    monkeypatch.setenv("CCTALLY_AS_OF",
                       WINDOW_END.isoformat().replace("+00:00", "Z"))

    class _Args:
        source = "claude"
        account = None
        window = "this-week"
        speed = None
        emit_json = False
        json = False
        reveal_projects = False
        tz = None

    assert diagnosis.cmd_explain(_Args()) == 3
    err = capsys.readouterr().err
    assert "store_unavailable" in err
    if refusal is not None:
        assert "stats.db could not be read" in err, err
        for leak in ("schema_ahead", "lock is absent", "recovery is pending",
                     "Errno", "/private/x", "is not readable"):
            assert leak not in err, err


# --- setup exposes the wrapper ------------------------------------------

def test_setup_symlinks_the_explain_wrapper():
    """`cctally-explain` ships in package.json, .mirror-allowlist and the
    shellcheck target list. Absent from SETUP_SYMLINK_NAMES, `setup` would
    never expose it and `repair-symlinks` would never heal it."""
    ns = load_script()
    assert "cctally-explain" in ns["SETUP_SYMLINK_NAMES"]


# --- #1144 S1 §6.11.2: the CLI-only Antigravity leg ------------------------

_AG_AS_OF = "2026-11-28T23:00:00Z"


def _ag_explain_home(tmp_path, monkeypatch, scenarios=()):
    """A redirected install whose Antigravity leg reads ``scenarios``
    (nothing staged: no Antigravity root at all), synced once through the
    ordinary `cache-sync`, then clocked to the corpus day."""
    from test_source_aware_cli import _ag_stage
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    acc = _ag_stage(tmp_path, monkeypatch, scenarios)
    if scenarios:
        assert ns["main"](["cache-sync", "--source", "antigravity"]) == 0
    monkeypatch.setenv("CCTALLY_AS_OF", _AG_AS_OF)
    return ns, acc


def _ag_explain(ns, capsys, *argv):
    code = ns["main"](["explain", "--json", "--tz", "utc", *argv])
    captured = capsys.readouterr()
    return code, (json.loads(captured.out) if captured.out else None), captured.err


def _ag_oracle_usd(acc, scenarios):
    from test_source_aware_cli import _ag_oracle
    return _ag_oracle(acc, scenarios)["nano"] / 1e9


def test_explain_antigravity_without_stats_store(tmp_path, monkeypatch, capsys):
    """F9: a direct Antigravity explain that opens stats.db or conversations
    (creating or migrating them), runs the legacy two-provider worker, needs
    a subscription-week anchor, or syncs, does owner work a read must not
    do. With every legacy opener refused it answers from cache.db alone, on
    calendar weeks, against Antigravity's own priced denominator."""
    scenarios = ["app", "cli"]
    ns, acc = _ag_explain_home(tmp_path, monkeypatch, scenarios)
    capsys.readouterr()
    sources = ns["_cctally_diagnosis"]._sources()
    ingest = sys.modules["_cctally_antigravity_ingest"]

    def refuse(*_args, **_kwargs):
        raise AssertionError("a legacy diagnosis store or a sync was reached")

    query = sources.query_session
    monkeypatch.setattr(sources, "command_query_phase", refuse)
    monkeypatch.setattr(sources, "build_diagnosis", refuse)
    monkeypatch.setattr(sources, "query_session",
                        lambda kind: query(kind) if kind == "cache" else refuse())
    monkeypatch.setattr(ingest, "sync_antigravity_cache", refuse)
    code, payload, _err = _ag_explain(ns, capsys, "--source", "antigravity")
    assert code == 0
    assert payload["windowBasis"] == "calendar"
    assert payload["window"]["startAt"] == "2026-11-23T00:00:00Z"  # Monday
    (result,) = payload["results"]
    assert result["source"] == "antigravity"
    usd = result["denominator"]["usd"]
    assert usd["state"] == "available"
    assert usd["value"] == pytest.approx(_ag_oracle_usd(acc, scenarios), abs=1e-9)
    assert result["antigravityCoverage"]["lastSyncUtc"] is not None
    causes = {c["contributorClass"]: (c["verdict"], c["code"]) for c in result["classes"]}
    for kind in ("five_hour_bursts", "short_high_context", "cache_churn"):
        assert causes[kind] == ("withheld", "signal_unavailable"), kind
    assert causes["model_mix"] == ("withheld", "insufficient_population")
    share = tmp_path / ".local" / "share" / "cctally"
    assert not (share / "stats.db").exists()
    assert not (share / "conversations.db").exists()


def _unreadable_legacy(sources):
    """The legacy two-provider report with both stores unreadable."""
    def build(scope, *, measured_at=None, transcripts_visible):
        results = [sources._unavailable_provider_result(
            sources.DiagnosisScope(
                source=name, account_key=None, window_start=scope.window_start,
                window_end=scope.window_end, display_tz=scope.display_tz,
                label=scope.label),
            transcripts_visible=transcripts_visible) for name in ("claude", "codex")]
        return sources.kernel.build_report(
            sources._iso_z(measured_at), scope.window(), results)
    return build


def _healthy_legacy(sources):
    """A legacy report whose one measured provider found no contributor."""
    kernel = sources.kernel

    def build(scope, *, measured_at=None, transcripts_visible):
        pop = kernel.PopulationCoverage(
            requested_start=scope.window_start_iso, requested_end=scope.window_end_iso,
            usd_coverage=1.0, support_units=50)
        denominator = kernel.Denominator(
            identity="totalExplainedRetainedCost", source="codex", account_key=None,
            window_start=scope.window_start_iso, window_end=scope.window_end_iso,
            population_digest="", usd=kernel.available(1.0, pop))
        classes = [kernel.ClassResult(spec.kind, kernel.VerdictState.NO_CONTRIBUTOR.value,
                                      None, (), pop)
                   for spec in kernel.CONTRIBUTOR_REGISTRY]
        return kernel.build_report(sources._iso_z(measured_at), scope.window(), [
            kernel.build_provider_result("codex", None, None, denominator, classes)])
    return build


def test_explain_antigravity_states_keep_legacy_exit(tmp_path, monkeypatch, capsys):
    """F12: an absent or empty Antigravity leg that answers for unreadable
    legacy stores turns their exit 3 into 0, and one counted in the verdict
    rewrites a legacy report. Absent and empty both keep exit 3 and the
    legacy results byte-for-byte; a direct empty run exits 0, a direct
    unavailable run 3; a partly priced window qualifies its denominator; a
    populated All run keeps one denominator per provider; and the dashboard
    route's provider set is unchanged."""
    window = ["--window", "2026-07-01..2026-07-02"]
    ns, acc = _ag_explain_home(tmp_path / "absent", monkeypatch)
    sources = ns["_cctally_diagnosis"]._sources()
    monkeypatch.setattr(sources, "build_diagnosis", _unreadable_legacy(sources))
    code, absent, _ = _ag_explain(ns, capsys, "--source", "all", *window)
    assert code == 3
    assert absent["results"][2]["code"] == "antigravity_store_absent"
    legacy = {k: absent[k] for k in ("overallVerdict", "overallCode",
                                     "applicableClassCount", "withheldClassCount")}
    assert legacy["applicableClassCount"] == sum(
        r["applicableClassCount"] for r in absent["results"][:2])
    # A healthy legacy verdict is not rewritten by an absent leg either.
    with monkeypatch.context() as m:
        m.setattr(sources, "build_diagnosis", _healthy_legacy(sources))
        code, healthy, _ = _ag_explain(ns, capsys, "--source", "all", *window)
    assert code == 0
    assert healthy["overallVerdict"] == "no_contributor_detected"
    assert healthy["overallCode"] is None and healthy["withheldClassCount"] == 0

    scenarios = ["app", "third-party"]
    ns, acc = _ag_explain_home(tmp_path / "present", monkeypatch, scenarios)
    capsys.readouterr()
    sources = ns["_cctally_diagnosis"]._sources()
    with monkeypatch.context() as m:
        m.setattr(sources, "build_diagnosis", _unreadable_legacy(sources))
        code, empty, _ = _ag_explain(ns, capsys, "--source", "all", *window)
    assert code == 3
    assert empty["results"][:2] == absent["results"][:2]
    assert empty["results"][2]["code"] == "insufficient_population"
    assert empty["results"][2]["coverage"]["supportUnits"] == 0

    code, direct, _ = _ag_explain(ns, capsys, "--source", "antigravity", *window)
    assert code == 0 and direct["results"][0]["code"] == "insufficient_population"

    # Partly priced: the third-party calls are unpriced.
    code, partial, _ = _ag_explain(ns, capsys, "--source", "antigravity")
    assert code == 0
    usd = partial["results"][0]["denominator"]["usd"]
    assert usd["state"] == "available" and "pricing_coverage" in usd["qualifications"]
    attempts = acc.oracle_attempts("app") + acc.oracle_attempts("third-party")
    assert partial["results"][0]["coverage"]["pricingCoverage"] == pytest.approx(
        len(acc.oracle_attempts("app")) / len(attempts))

    import _cctally_db
    with monkeypatch.context() as m:
        m.setattr(_cctally_db, "accounting_admits_antigravity", lambda conn: False)
        code, unavailable, _ = _ag_explain(ns, capsys, "--source", "antigravity")
    assert code == 3
    assert unavailable["results"][0]["code"] == "provider_unavailable"

    # A populated All run: one denominator per provider, never summed.
    _seed_claude(ns, models=(("claude-opus-4-20250514", 50),
                             ("claude-haiku-4-20250514", 10)))
    code, populated, _ = _ag_explain(
        ns, capsys, "--source", "all", "--start-at", WINDOW_START.isoformat(),
        "--end-at", "2026-11-29T00:00:00+00:00")
    assert [r["denominator"]["source"] for r in populated["results"]] == [
        "claude", "codex", "antigravity"]
    assert populated["results"][2]["denominator"]["usd"]["value"] == pytest.approx(
        _ag_oracle_usd(acc, ["app"]), abs=1e-9)

    # `build_diagnosis` keeps the two-provider set whatever Antigravity
    # holds: each surface adds that leg itself, by the same rule.
    scope = sources.DiagnosisScope(
        source="all", account_key=None, window_start=WINDOW_START,
        window_end=dt.datetime(2026, 11, 29, tzinfo=UTC))
    with sources.command_query_phase():
        report = sources.build_diagnosis(scope, transcripts_visible=True)
    assert [r.source for r in report.results] == ["claude", "codex"]


def test_1278_provider_explain_leaves_equal_flat_source(
        both_providers_home, tmp_path, monkeypatch, capsys):
    """#1278 W7: `cctally <provider> explain` must match `explain --source
    <provider>` byte for byte in terminal and JSON output and exit code,
    accepting `--no-color` everywhere and `--speed`/`--account` where the
    provider supports them; otherwise a user invoking the grouped form sees
    different figures or a spurious error."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, both_providers_home)
    monkeypatch.setenv("CCTALLY_AS_OF", WINDOW_END.isoformat().replace("+00:00", "Z"))
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    capsys.readouterr()

    def run_inproc(target_ns, *argv):
        rc = target_ns["main"](list(argv))
        out = capsys.readouterr()
        return rc, out.out, out.err

    # Warm one-shot unknown-model warnings so the first call in the process
    # does not carry a stderr line the second call deduplicates.
    run_inproc(ns, "explain", "--source", "claude", *_WINDOW_FLAGS)

    for provider, extra, expect_acct in (
        ("claude", [*_WINDOW_FLAGS, "--no-color"], None),
        ("claude", [*_WINDOW_FLAGS, "--account", "unattributed", "--json"],
         "unattributed"),
        ("codex", [*_WINDOW_FLAGS, "--no-color"], None),
        ("codex", [*_WINDOW_FLAGS, "--speed", "fast", "--account",
                   "unattributed", "--json"], "unattributed"),
    ):
        flat = run_inproc(ns, "explain", "--source", provider, *extra)
        leaf = run_inproc(ns, provider, "explain", *extra)
        assert flat[0] == 0, (provider, extra, flat[2])
        assert leaf == flat, (provider, extra)
        if "--json" in extra:
            row = json.loads(leaf[1])["results"][0]
            assert row["source"] == provider
            assert row["accountKey"] == expect_acct
            assert row["denominator"]["usd"]["state"] == "available"
            assert row["denominator"]["usd"]["value"] > 0

    # Antigravity: both populated (exit 0) and accounting unavailable (exit 3).
    ag_ns, _acc = _ag_explain_home(tmp_path / "ag-leaf", monkeypatch, ["app"])
    capsys.readouterr()

    for extra in (["--no-color"], ["--json"]):
        flat = run_inproc(ag_ns, "explain", "--source", "antigravity", *extra)
        leaf = run_inproc(ag_ns, "antigravity", "explain", *extra)
        assert flat[0] == 0, (extra, flat[2])
        assert leaf == flat, extra
        if "--json" in extra:
            row = json.loads(leaf[1])["results"][0]
            assert row["source"] == "antigravity"
            assert row["denominator"]["usd"]["state"] == "available"
            assert row["denominator"]["usd"]["value"] > 0

    import _cctally_db
    with monkeypatch.context() as m:
        m.setattr(_cctally_db, "accounting_admits_antigravity", lambda conn: False)
        flat = run_inproc(ag_ns, "explain", "--source", "antigravity", "--json")
        leaf = run_inproc(ag_ns, "antigravity", "explain", "--json")
    assert flat[0] == 3
    assert leaf == flat
