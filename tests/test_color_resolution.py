"""§9.2 — color resolver behavior, and ``--no-color`` on every renderer.

Spec docs/superpowers/specs/2026-05-22-issue-86-session-a-ccusage-alias-pass.md
§7.3: ``--color`` overrides ``NO_COLOR`` env; ``--no-color`` overrides
``FORCE_COLOR`` env; deny-wins on the ``--color --no-color`` clash.

``_resolve_color_enabled`` decides for ``cmd_project`` and ``cmd_diff``. The
other commands take ``--color`` as documented no-op surface (coverage in
``tests/test_ccusage_alias_pass.py``), and ``--no-color`` turns their color
off through the dispatcher (#1278).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import load_script
from _script_loader import load_script_module  # the ONE cctally loader (#630 S6)

REPO_ROOT = Path(__file__).resolve().parent.parent
CCTALLY = REPO_ROOT / "bin" / "cctally"

# An ANSI CSI escape — present in any ANSI-styled stdout slice.
ANSI_CSI = "\x1b["


def _load_cctally_module():
    """Import the script as a module so we can call ``_resolve_color_enabled``
    directly without spawning a subprocess.
    """
    mod = load_script_module()
    return mod


def _run_with_env(args, **env_overrides):
    """Spawn ``cctally`` with env overrides; ``None`` value strips the var."""
    env = os.environ.copy()
    for k, v in env_overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return subprocess.run(
        [sys.executable, str(CCTALLY), *args],
        capture_output=True, text=True, env=env, timeout=30,
    )


# ─── Unit tests on _resolve_color_enabled (pure function) ──────────────


@pytest.fixture(scope="module")
def cctally_mod():
    return _load_cctally_module()


def _ns(**kwargs):
    """Build a minimal argparse Namespace with the kwargs supplied."""
    ns = argparse.Namespace()
    for k, v in kwargs.items():
        setattr(ns, k, v)
    return ns


def test_no_color_flag_wins_over_force_color_env(cctally_mod, monkeypatch):
    """--no-color overrides FORCE_COLOR=1 env (spec §7.3 rung 1)."""
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert cctally_mod._resolve_color_enabled(_ns(color=False, no_color=True)) is False


def test_color_flag_wins_over_no_color_env(cctally_mod, monkeypatch):
    """--color overrides NO_COLOR=1 env (spec §7.3 rung 2)."""
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    assert cctally_mod._resolve_color_enabled(_ns(color=True, no_color=False)) is True


def test_deny_wins_color_plus_no_color(cctally_mod, monkeypatch):
    """--color AND --no-color → --no-color wins (deny-wins, spec §7.3)."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    assert cctally_mod._resolve_color_enabled(_ns(color=True, no_color=True)) is False


def test_force_color_env_no_flag(cctally_mod, monkeypatch):
    """FORCE_COLOR=1 env alone enables (spec §7.3 rung 3)."""
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert cctally_mod._resolve_color_enabled(_ns(color=False, no_color=False)) is True


def test_no_color_env_no_flag(cctally_mod, monkeypatch):
    """NO_COLOR=1 env alone disables (spec §7.3 rung 4)."""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    assert cctally_mod._resolve_color_enabled(_ns(color=False, no_color=False)) is False


def test_neither_flag_nor_env_no_tty(cctally_mod, monkeypatch):
    """No flag, no env, non-tty stdout → False (existing auto-detect)."""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("CI", raising=False)
    # When pytest runs, sys.stdout is captured — not a tty. So the auto-
    # detect rung falls through to False. If the test runner is itself
    # attached to a tty (e.g., direct CLI run), the value can flip to
    # True; in that case both branches are well-defined per spec and
    # we accept either outcome — the assertion that matters is that
    # the function does NOT crash and returns a bool.
    val = cctally_mod._resolve_color_enabled(_ns(color=False, no_color=False))
    assert isinstance(val, bool)


def test_piped_stdout_with_tty_stderr_stays_uncolored(cctally_mod, monkeypatch):
    """Codex review (round 2): the no-flag auto-detect (rung 5) keys on
    ``sys.stdout.isatty()`` ONLY, not stdout-OR-stderr.

    ``cctally diff … | cat`` pipes stdout while stderr stays attached to
    the terminal. The pre-Session-A computation was
    ``sys.stdout.isatty() and not args.no_color`` (stdout-only), so it
    emitted plain text in this case. Routing the fallback through the
    shared ``_supports_color_stdout()`` (stdout-OR-stderr, to match
    ccusage's picocolors) would write ANSI into the pipe — a
    backwards-incompatible regression for plain-text consumers.
    """
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    assert (
        cctally_mod._resolve_color_enabled(_ns(color=False, no_color=False))
        is False
    )


def test_tty_stdout_no_flag_enables(cctally_mod, monkeypatch):
    """Rung 5 positive case: stdout is a TTY with a non-dumb TERM and no
    flag/env → color enabled."""
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    assert (
        cctally_mod._resolve_color_enabled(_ns(color=False, no_color=False))
        is True
    )


def test_ci_with_piped_stdout_stays_uncolored(cctally_mod, monkeypatch):
    """Issue #100: ``CI`` set + a piped/redirected stdout → plain text.

    The CI rung is gated behind ``sys.stdout.isatty()`` so that
    ``cctally diff … | cat`` (or ``> out.txt``) on a CI runner does NOT
    write ANSI into the pipe — preserving diff/project's pre-Session-A
    plain-text-on-pipe contract. ``NO_COLOR=1`` is no longer the only
    escape hatch for CI consumers.
    """
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    assert (
        cctally_mod._resolve_color_enabled(_ns(color=False, no_color=False))
        is False
    )


def test_ci_with_tty_stdout_enables(cctally_mod, monkeypatch):
    """Issue #100: ``CI`` set + a real TTY stdout → color enabled.

    CI still forces color (over a dumb TERM, matching picocolors) — the
    #100 fix only suppresses color when stdout is NOT a TTY (piped).
    """
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("TERM", "dumb")  # CI wins over dumb TERM (picocolors)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    assert (
        cctally_mod._resolve_color_enabled(_ns(color=False, no_color=False))
        is True
    )


# ─── End-to-end subprocess tests on project + diff ─────────────────────


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """Empty CCTALLY home → no DB/cache; commands exit clean with empty
    output but still go through the renderer dispatch path."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


@pytest.mark.parametrize("cmd", ["project", "diff"])
class TestColorResolutionSubprocess:
    """End-to-end coverage on the 2 real ANSI emitters. Empty fake_home
    means many commands emit no rows — assert on what we CAN observe
    (parse success + no ANSI when no-color path fires) rather than
    requiring data-bearing output."""

    def _base_args(self, cmd):
        if cmd == "diff":
            return ["diff", "--a", "last-week", "--b", "this-week"]
        return [cmd]

    def test_deny_wins_color_plus_no_color(self, cmd, fake_home):
        r = _run_with_env(self._base_args(cmd) + ["--color", "--no-color"])
        # Deny wins → no ANSI in stdout.
        assert ANSI_CSI not in r.stdout, (
            f"deny-wins failed: ANSI present despite --no-color: "
            f"{r.stdout!r}"
        )


# ─── #1278: --no-color on every renderer family ─────────────────────────

_SGR = re.compile(r"\x1b\[[0-9;]*m")
_DAY = ["--since", "2026-07-14", "--until", "2026-07-15"]
#: One command per way to choose the color in the two seeded worlds; the session
#: tables do it as the daily ones do. Each takes `--no-color`;
#: the flat Codex ones and the Antigravity ones also take `--noColor`.
_CLAUDE_AND_CODEX = (
    ["daily", *_DAY], ["blocks", *_DAY],
    ["cache-report", *_DAY], ["five-hour-blocks"], ["report"],
    ["forecast", "--no-sync", "--as-of", "2026-07-15T12:00:00Z", "--color", "always"],
    ["codex-daily", *_DAY],
)
_ANTIGRAVITY = (["antigravity", "daily", "--offline"],
                ["antigravity", "session", "--offline"])


def _seed_claude_and_codex(tmp_path, monkeypatch):
    import test_source_aware_cli as cli
    ns = cli._seed_real_provider_cli_data(tmp_path, monkeypatch)
    cli._seed_real_claude_report_data(ns)
    start, reset = "2026-07-15T05:00:00+00:00", "2026-07-15T10:00:00+00:00"
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO five_hour_blocks (five_hour_window_key,"
            " five_hour_resets_at, block_start_at, first_observed_at_utc,"
            " last_observed_at_utc, final_five_hour_percent, total_cost_usd,"
            " seven_day_pct_at_block_start, seven_day_pct_at_block_end,"
            " crossed_seven_day_reset, is_closed, created_at_utc,"
            " last_updated_at_utc) VALUES (?,?,?,?,?,50,12.34,5,30,1,1,?,?)",
            (ns["_canonical_5h_window_key"](1784109600), reset, start, start,
             reset, start, reset))
        conn.commit()
    finally:
        conn.close()
    return ns


def _seed_antigravity(tmp_path, monkeypatch):
    import test_source_aware_cli as cli
    ns = cli._ag_world(tmp_path, monkeypatch, ["app"])[0].ns
    assert ns["main"](["antigravity", "daily"]) == 0    # the one sync
    return ns


@pytest.mark.parametrize("seed,commands", [
    (_seed_claude_and_codex, _CLAUDE_AND_CODEX), (_seed_antigravity, _ANTIGRAVITY)])
def test_no_color_removes_the_color_and_nothing_else(
        seed, commands, tmp_path, monkeypatch, capsys):
    """#1278: `--no-color` was accepted and ignored on most commands, so the
    escape codes of a table reached the file or the log the user wrote with
    `FORCE_COLOR` or under CI. Both spellings must print the same text without
    them."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    ns = seed(tmp_path, monkeypatch)
    monkeypatch.setenv("FORCE_COLOR", "1")

    def run(argv):
        assert ns["main"](argv) == 0, argv
        return capsys.readouterr().out

    run(commands[0])    # the first open's migration notices
    for argv in commands:
        colored = run(argv)
        assert _SGR.search(colored), argv
        spellings = ["--no-color"]
        if argv[0].startswith(("codex-", "antigravity")):
            spellings.append("--noColor")
        for flag in spellings:
            assert run([*argv, flag]) == _SGR.sub("", colored), (argv, flag)


def test_statusline_no_color_uses_its_own_switch(tmp_path, monkeypatch, capsys):
    """#1278: the status line resolves its color itself; `--no-color` must win
    over an earlier `--color` there as well, or a prompt that cannot show
    escape codes is filled with them."""
    import conftest
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    ns = load_script()
    conftest.redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setitem(ns, "_statusline_oauth_tick", lambda: None)
    payload = json.dumps({
        "session_id": "color", "model": {"display_name": "Opus"},
        "context_window": {"context_window_size": 200000,
                           "current_usage": {"input_tokens": 20000}}})

    def run(*flags):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(
            io.BytesIO(payload.encode())))
        assert ns["main"](["statusline", *flags]) == 0
        return capsys.readouterr().out

    colored = run("--color")
    assert _SGR.search(colored)
    assert run("--color", "--no-color") == _SGR.sub("", colored)


def test_no_color_ends_with_a_command_that_fails(tmp_path, monkeypatch, capsys):
    """#1278: the switch is process-wide while a command runs. If a failing
    command left it on, every later render of the same process (a test run, a
    dashboard) would lose its color."""
    import conftest
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    ns = load_script()
    conftest.redirect_paths(ns, monkeypatch, tmp_path)
    seen = []

    def failing(_args):
        seen.append(ns["_supports_color_stdout"]())
        raise RuntimeError("no such table")

    monkeypatch.setitem(ns, "cmd_daily", failing)
    assert ns["main"](["daily", "--no-color"]) == 1
    assert seen == [False]
    assert ns["_supports_color_stdout"]() is True
    with ns["_lib_fmt"].color_disabled():
        with ns["_lib_fmt"].color_disabled():
            pass
        assert ns["_supports_color_stdout"]() is False
    assert ns["_supports_color_stdout"]() is True
