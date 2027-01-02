"""Structural routing checks for the provider subgroups (`cctally claude`,
`cctally codex`, `cctally antigravity`).

Issue #86 Session B. Parses argv through ``build_parser()`` and asserts the
wiring directly (independent of fixtures): each subgroup leaf resolves to the
same ``cmd_*`` implementation as its flat alias, ``args.command`` resolves to
the leaf name (so banner-suppression keys match the flat forms), bare subgroups
require a command, and the flat forms still route (guards the extract-to-builder
refactor).

Issue #1278. ``template_findings`` holds the three groups to one template:
the leaves, their order, and the flags each one must and must not take. The
tables below are the template; `docs/cli-contract.md` describes it in prose.
"""
import argparse
import sys

import pytest
from conftest import load_script

# Loaded once; build_parser() is pure (no I/O), so a single namespace suffices.
_NS = load_script()
# Capture the cctally module object backing _NS. After the parser extraction
# (2026-05-30), build_parser lives in the _cctally_parser sibling and resolves
# the staying cmd_* handlers via the call-time `_cctally()` accessor
# (`sys.modules["cctally"]`). A later test module's `load_script()` rebinds
# `sys.modules["cctally"]` to a fresh instance, so we re-pin it to _NS's module
# before parsing — restoring the pre-extraction invariant that `args.func` is
# identically _NS's cmd_* object regardless of collection order.
_MOD = sys.modules["cctally"]
_PARSER = _MOD._cctally_parser


def _parse(argv):
    sys.modules["cctally"] = _MOD
    return _NS["build_parser"]().parse_args(argv)


CLAUDE_LEAVES = {
    "daily": "cmd_daily",
    "monthly": "cmd_monthly",
    "weekly": "cmd_weekly",
    "session": "cmd_session",
    "blocks": "cmd_blocks",
}
CODEX_LEAVES = {
    "daily": "cmd_codex_daily",
    "monthly": "cmd_codex_monthly",
    "session": "cmd_codex_session",
    "weekly": "cmd_codex_weekly",
}


@pytest.mark.parametrize("leaf,func_name", CLAUDE_LEAVES.items())
def test_claude_subgroup_routes_to_flat_impl(leaf, func_name):
    args = _parse(["claude", leaf])
    assert args.func is _NS[func_name]
    assert args.command == leaf  # nested dest overwrites parent -> leaf name


@pytest.mark.parametrize("leaf,func_name", CODEX_LEAVES.items())
def test_codex_subgroup_routes_to_flat_impl(leaf, func_name):
    args = _parse(["codex", leaf])
    assert args.func is _NS[func_name]
    assert args.command == leaf


def test_bare_subgroups_require_a_command():
    for grp in (["claude"], ["codex"]):
        with pytest.raises(SystemExit):
            _parse(grp)


def test_flat_forms_still_route():
    assert _parse(["daily"]).func is _NS["cmd_daily"]
    assert _parse(["monthly"]).func is _NS["cmd_monthly"]
    assert _parse(["weekly"]).func is _NS["cmd_weekly"]
    assert _parse(["session"]).func is _NS["cmd_session"]
    assert _parse(["blocks"]).func is _NS["cmd_blocks"]
    assert _parse(["codex-daily"]).func is _NS["cmd_codex_daily"]
    assert _parse(["codex-monthly"]).func is _NS["cmd_codex_monthly"]
    assert _parse(["codex-session"]).func is _NS["cmd_codex_session"]
    assert _parse(["codex-weekly"]).func is _NS["cmd_codex_weekly"]


def test_recompute_banner_suppression_parity_flat_vs_subgroup(monkeypatch):
    """The recompute-migration banner gate (`_recompute_banner_should_emit` in
    the `_cctally_db` sibling) reads `sys.argv` directly because migration
    handlers don't receive `args`. Before issue #86 Session B's leaf resolution
    it keyed off `sys.argv[1]` only, so `cctally claude blocks` (argv[1] ==
    "claude", not suppressed) would emit the banner while flat `cctally blocks`
    (argv[1] == "blocks", suppressed) would not — diverging from the spec §3
    parity invariant. This asserts both forms suppress/emit identically.
    """
    db = _NS["_cctally_db"]
    cases = [
        (["cctally", "blocks"], False),           # suppressed (flat)
        (["cctally", "claude", "blocks"], False),  # MUST also be suppressed (subgroup)
        (["cctally", "daily"], True),             # not suppressed (flat)
        (["cctally", "claude", "daily"], True),    # not suppressed (subgroup)
        # Only the ccusage drop-in `blocks` is suppressed. A quota leaf of the
        # same name is another command (#1278).
        (["cctally", "five-hour-blocks"], True),
        (["cctally", "claude", "quota", "blocks"], True),
        (["cctally", "codex", "quota", "blocks"], True),
        (["cctally", "antigravity", "quota", "blocks"], True),
    ]
    for argv, expected in cases:
        monkeypatch.setattr(db.sys, "argv", argv)
        assert db._recompute_banner_should_emit(data_present=True) is expected, argv


# ── #1278: one template for the three provider groups ─────────────────────

#: The leaves the providers share, in `--help` order, each with its pillar.
TEMPLATE = {
    ("daily",): "accounting",
    ("monthly",): "accounting",
    ("weekly",): "accounting",
    ("session",): "accounting",
    ("project",): "analytics",
    ("diff",): "analytics",
    ("range-cost",): "analytics",
    ("cache-report",): "analytics",
    ("report",): "analytics",
    ("explain",): "analytics",
    ("percent-breakdown",): "quota",
    ("quota", "history"): "quota",
    ("quota", "statusline"): "quota",
    ("quota", "forecast"): "quota",
    ("quota", "blocks"): "quota",
    ("quota", "breakdown"): "quota",
    ("quota", "reset"): "quota",
    ("quota", "rate"): "quota",
}

#: The leaves of one provider alone. They come after the shared ones.
EXTENSIONS = {
    ("claude", ("blocks",)): "ccusage drop-in; upstream has it for Claude only",
    ("claude", ("statusline",)): "the live Claude Code status line (ccusage drop-in)",
}

_NO_ACCOUNT = "stored Antigravity calls do not name their account"
_NO_INSTANT = "prints no time and reads no calendar date in a display zone"

#: What a provider deliberately lacks: a shared leaf, or one required option
#: of a leaf. An entry that no longer applies is a finding too.
EXCEPTIONS = {
    ("claude", ("quota", "history")):
        "Claude keeps no history of single quota readings to show",
    ("claude", ("quota", "statusline")):
        "the live `claude statusline` is the Claude status line",
    ("codex", ("quota", "reset")):
        "Codex names its own windows, so no reset is recorded by hand",
    ("codex", ("quota", "rate")): "metering-rate calibration exists for Claude only",
    ("antigravity", ("quota", "rate")):
        "metering-rate calibration exists for Claude only",
    ("antigravity", ("daily",), "--account"): _NO_ACCOUNT,
    ("antigravity", ("monthly",), "--account"): _NO_ACCOUNT,
    ("antigravity", ("session",), "--account"): _NO_ACCOUNT,
    ("claude", ("range-cost",), "--tz"): _NO_INSTANT,
    ("codex", ("range-cost",), "--tz"): _NO_INSTANT,
    ("antigravity", ("range-cost",), "--tz"): _NO_INSTANT,
    ("claude", ("quota", "reset"), "--tz"):
        "the flat `record-credit` reads and prints UTC",
    ("claude", ("quota", "rate"), "--tz"): "the flat `quota` prints plain dates",
    ("claude", ("report",), "--config"): "the flat `report` has no --config",
    ("codex", ("report",), "--config"): "the flat `report` has no --config",
    ("antigravity", ("report",), "--config"): "the flat `report` has no --config",
    ("claude", ("explain",), "--config"): "the flat `explain` has no --config",
    ("codex", ("explain",), "--config"): "the flat `explain` has no --config",
    ("antigravity", ("explain",), "--config"): "the flat `explain` has no --config",
}

_SHARE_OUT = {"--format", "--theme", "--no-branding", "--output", "--copy",
              "--open"}
_SHARE = {"--json", *_SHARE_OUT}
#: The options every leaf takes, those outside the pillars too.
REQUIRED_EVERYWHERE = {"--no-color"}
#: The options every leaf of a pillar takes, on every provider.
REQUIRED = {
    "accounting": {"-s", "--since", "-u", "--until", "-o", "--order", "--tz", "-z",
                   "--timezone", "-O", "--offline", "--no-offline", "--compact",
                   "--color", "--config", "--reveal-projects", *_SHARE},
    "analytics": {"--json", "--tz", "--config", "--reveal-projects"},
    "quota": {"--json", "--tz"},
}
#: The same for one provider's pillar.
REQUIRED_PILLAR = {
    # Upstream's spelling of --no-color, for the scripts that use it.
    ("codex", "accounting"): {"--noColor"},
    ("antigravity", "accounting"): {"--noColor", "--no-sync"},
}
#: The same for one leaf path.
REQUIRED_LEAF = {
    ("daily",): {"-b", "--breakdown", "--account"},
    ("monthly",): {"-b", "--breakdown", "--account"},
    ("weekly",): {"-b", "--breakdown", "--calendar-weeks", "--account"},
    ("session",): {"-b", "--breakdown", "-i", "--id", "--top-n", "--account"},
    ("project",): _SHARE_OUT,
    ("diff",): _SHARE_OUT,
    ("range-cost",): _SHARE_OUT,
    ("cache-report",): _SHARE_OUT,
    ("report",): {*_SHARE_OUT, "--weeks"},
    ("explain",): {"--window", "--start-at", "--end-at"},
    ("percent-breakdown",): {"--account"},
    ("quota", "breakdown"): {"--ago"},
}

_MODE = {"-m", "--mode"}
_ANOMALY = {"--anomaly-threshold-pp", "--anomaly-window-days", "--no-anomaly"}
_SYNC_WEEK = {"--week-start-name", "--mode", "--offline", "--project"}
#: What one provider's leaf keeps: options that must not get lost when the
#: groups are made alike.
PROTECTED = {
    ("claude", ("daily",)): {*_MODE, "--instances", "--project", "--project-aliases"},
    ("claude", ("monthly",)): _MODE,
    ("claude", ("weekly",)): _MODE,
    ("claude", ("session",)): _MODE,
    ("claude", ("blocks",)): {*_MODE, "--active", "--recent", "--token-limit",
                              "--session-length"},
    ("claude", ("statusline",)): {"--visual-burn-rate", "--usage-only"},
    ("claude", ("range-cost",)): {*_MODE, "--total-only", "--account"},
    ("claude", ("cache-report",)): {*_ANOMALY, "--account"},
    ("claude", ("project",)): {"--account"},
    ("claude", ("diff",)): {"--account"},
    ("claude", ("report",)): {*_SYNC_WEEK, "--detail", "--sync-current", "--account"},
    ("claude", ("explain",)): {"--account"},
    ("claude", ("quota", "forecast")): {"--targets", "--explain", "--status-line",
                                        "--format"},
    ("claude", ("quota", "blocks")): {"--breakdown", "--format"},
    ("claude", ("quota", "breakdown")): {"--block-start"},
    ("claude", ("quota", "rate")): {"--watch-from", "--reset-calibration"},
    ("codex", ("range-cost",)): {"--total-only", "--speed"},
    ("codex", ("report",)): {"--detail", "--sync-current", "--speed"},
    ("codex", ("explain",)): {"--account", "--speed"},
    ("antigravity", ("report",)): {"--account"},
}

#: What a fixed provider cannot use and so must not offer.
PROHIBITED = {
    "claude": {"--source", "--speed"},
    "codex": {"--source"},
    "antigravity": {"--source", "--speed"},
}
PROHIBITED_LEAF = {
    ("codex", ("project",)): {"--account"},
    ("codex", ("diff",)): {"--account"},
    ("codex", ("range-cost",)): {"--account", *_MODE},
    ("codex", ("cache-report",)): {"--account", *_ANOMALY},
    ("codex", ("report",)): {*_SYNC_WEEK, "--account"},
    ("antigravity", ("project",)): {"--account"},
    ("antigravity", ("diff",)): {"--account"},
    ("antigravity", ("range-cost",)): {"--account", *_MODE, "--total-only"},
    ("antigravity", ("cache-report",)): {"--account", *_ANOMALY},
    ("antigravity", ("report",)): {*_SYNC_WEEK, "--detail", "--sync-current"},
    ("antigravity", ("explain",)): {"--account"},
}

_SORTS = {"claude": {"date", "recent", "cost", "net", "cache", "anomaly"},
          "codex": {"date", "recent", "cost", "reuse"},
          "antigravity": {"date", "recent", "cost"}}
_PROJECT_SORTS = {"claude": {"cost", "used", "name", "last-seen"},
                  "codex": {"cost", "name", "last-seen"},
                  "antigravity": {"cost", "name", "last-seen"}}
SORT_CHOICES = {
    **{(p, ("cache-report",)): choices for p, choices in _SORTS.items()},
    **{(p, ("project",)): choices for p, choices in _PROJECT_SORTS.items()},
}


def _subparsers(parser):
    return next((a for a in parser._actions
                 if isinstance(a, argparse._SubParsersAction)), None)


def provider_groups(parser):
    """``{name: parser}``: the top-level commands whose own subcommand lands
    in ``command``, which is what makes a group a provider group."""
    return {name: node for name, node in _subparsers(parser).choices.items()
            if getattr(_subparsers(node), "dest", None) == "command"}


def leaves(node, prefix=()):
    """``{path: parser}`` in `--help` order."""
    sub = _subparsers(node)
    if sub is None:
        return {prefix: node}
    return {path: leaf for name, child in sub.choices.items()
            for path, leaf in leaves(child, (*prefix, name)).items()}


def _options(leaf):
    return {option: action for action in leaf._actions
            for option in action.option_strings}


def template_findings(parser):
    """Every way the built parser departs from the template, as text that
    starts with the leaf's name."""
    found = []
    groups = provider_groups(parser)
    known = _PARSER._PHYSICAL_PROVIDER_SOURCES
    if tuple(groups) != tuple(known):
        found.append(f"provider groups {tuple(groups)} are not {tuple(known)}")
    for provider, group in groups.items():
        actual = leaves(group)
        expected = [
            *(path for path in TEMPLATE if (provider, path) not in EXCEPTIONS),
            *(path for owner, path in EXTENSIONS if owner == provider)]

        def name(path):
            return " ".join((provider, *path))

        found += [f"{name(path)}: missing" for path in expected if path not in actual]
        for path in actual:
            if (provider, path) in EXCEPTIONS:
                found.append(f"{name(path)}: stale exception, the leaf exists")
            elif path not in expected:
                found.append(f"{name(path)}: not in the template")
        order = [path for path in actual if path in expected]
        wanted = [path for path in expected if path in actual]
        if order != wanted:
            found.append(f"{provider}: leaves in another order: {order}")
        for path, leaf in actual.items():
            options = _options(leaf)
            pillar = TEMPLATE.get(path)
            needed = {*REQUIRED_EVERYWHERE, *REQUIRED.get(pillar, ()),
                      *REQUIRED_PILLAR.get((provider, pillar), ()),
                      *REQUIRED_LEAF.get(path, ()),
                      *PROTECTED.get((provider, path), ())}
            for option in sorted(needed):
                excused = (provider, path, option) in EXCEPTIONS
                if option in options and excused:
                    found.append(f"{name(path)}: stale exception, {option} exists")
                elif option not in options and not excused:
                    found.append(f"{name(path)}: {option} is missing")
            banned = {*PROHIBITED[provider], *PROHIBITED_LEAF.get((provider, path), ())}
            found += [f"{name(path)}: {option} has no use here"
                      for option in sorted(banned & set(options))]
            if "--tz" in options and options["--tz"].type is not _PARSER._argparse_tz:
                found.append(f"{name(path)}: --tz is not validated")
            if pillar == "analytics" and leaf.get_default("source") != provider:
                found.append(f"{name(path)}: reads source {leaf.get_default('source')}")
            sorts = SORT_CHOICES.get((provider, path))
            if sorts is not None and set(options["--sort"].choices) != sorts:
                found.append(f"{name(path)}: --sort offers {options['--sort'].choices}")
    return found


def _built():
    sys.modules["cctally"] = _MOD
    return _NS["build_parser"]()


def test_every_provider_follows_the_template():
    """A provider gains or loses a command, or a flag spelling, that the
    others have: a user who knows one group types it under another and gets a
    usage error, or an option that is accepted and then refused or ignored."""
    assert template_findings(_built()) == []


def _drop_option(leaf, option):
    action = _options(leaf)[option]
    for spelling in action.option_strings:
        del leaf._option_string_actions[spelling]
    leaf._actions.remove(action)


def _extra_leaf(groups):
    _subparsers(groups["codex"]).add_parser("blocks")


def _removed_leaf(groups):
    del _subparsers(groups["antigravity"]).choices["report"]


def _removed_tz(groups):
    _drop_option(leaves(groups["claude"])[("quota", "blocks")], "--tz")


def _untyped_tz(groups):
    _options(leaves(groups["antigravity"])[("percent-breakdown",)])["--tz"].type = None


def _prohibited_option(groups):
    leaves(groups["codex"])[("project",)].add_argument("--account")


def _stale_exception(groups):
    _subparsers(_subparsers(groups["claude"]).choices["quota"]).add_parser("history")


@pytest.mark.parametrize("mutate,finding", [
    (_extra_leaf, "codex blocks: not in the template"),
    (_removed_leaf, "antigravity report: missing"),
    (_removed_tz, "claude quota blocks: --tz is missing"),
    (_untyped_tz, "antigravity percent-breakdown: --tz is not validated"),
    (_prohibited_option, "codex project: --account has no use here"),
    (_stale_exception, "claude quota history: stale exception, the leaf exists"),
])
def test_the_template_guard_reports_each_kind_of_drift(mutate, finding):
    """A guard that cannot fail lets the groups drift apart again unseen."""
    parser = _built()
    mutate(provider_groups(parser))
    assert finding in template_findings(parser)


def _minimal_argv(leaf):
    """The shortest arguments ``leaf`` accepts."""
    needed = [a for a in leaf._actions if a.required]
    needed += [g._group_actions[0] for g in leaf._mutually_exclusive_groups
               if g.required]
    return [word for a in needed for word in (
        a.option_strings[-1], str(next(iter(a.choices))) if a.choices else "1")]


@pytest.mark.parametrize("path,flat", [
    (("percent-breakdown",), "percent-breakdown"),
    (("quota", "forecast"), "forecast"),
    (("quota", "blocks"), "five-hour-blocks"),
    (("quota", "breakdown"), "five-hour-breakdown"),
    (("quota", "reset"), "record-credit"),
    (("quota", "rate"), "quota"),
])
def test_claude_aliases_take_the_flat_identity(path, flat):
    """A Claude quota leaf that parses to another function, identity or
    default than its flat command prints other numbers, or is treated as a
    read-only command although `quota reset` writes."""
    assert _PARSER.CLAUDE_FLAT_COMMANDS[path] == flat
    extra = ["--to", "31"] if flat == "record-credit" else []
    alias = vars(_parse(["claude", *path, *extra]))
    assert alias["func"] is _parse([flat, *extra]).func
    assert alias["command"] == flat
    assert alias.pop("quota_command", None) == (path[1] if path[1:] else None)
    assert alias == vars(_parse([flat, *extra]))


def test_resolve_flat_command_agrees_with_the_parser():
    """The migration notice reads the raw arguments, before they are parsed.
    When it reads another command than the parser, it is printed into output
    that a script consumes, or hidden from a report the user reads."""
    resolve = _PARSER.resolve_flat_command
    for provider, group in provider_groups(_built()).items():
        for path, leaf in leaves(group).items():
            argv = [provider, *path, *_minimal_argv(leaf)]
            assert resolve(argv) == _parse(argv).command, argv
    for argv, expected in (
            ([], None), (["blocks"], "blocks"), (["claude"], "claude"),
            (["claude", "--help"], "--help"), (["claude", "quota"], "quota"),
            (["codex", "quota", "blocks"], "quota"),
            (["antigravity", "quota", "blocks"], "quota")):
        assert resolve(argv) == expected, argv


def test_claude_quota_needs_a_leaf():
    """`claude quota` without a leaf must not run the flat `quota`, which can
    store a calibration."""
    with pytest.raises(SystemExit) as raised:
        _parse(["claude", "quota"])
    assert raised.value.code == 2
