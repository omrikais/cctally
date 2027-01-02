"""cctally CLI argument-parser construction (eager sibling).

Holds the full argparse tree: build_parser() loops over the ordered
_REGISTRATION table (`_Reg` rows) of per-command `_build_*_parser` builders
(#279 S6 W3 — table order is registration order is --help order), the
_add_*_args helpers incl. _add_since_until_args, _share_validate_args, the
_nonneg_int type validator, and CLIHelpFormatter. Loaded eagerly by bin/cctally;
every symbol is re-exported into the cctally namespace. cmd_* handlers and other
bin/cctally-staying globals are reached via the call-time _cctally() accessor;
the table stores builder callables + literal help_text/xref + the __preview
predicate lambda — nothing is resolved at import time.

Spec: docs/superpowers/specs/2026-05-30-parser-share-extraction-design.md
"""
from __future__ import annotations

import argparse
import sys
import textwrap
from typing import NamedTuple, Sequence

from _cctally_core import WEEKDAY_MAP
from _lib_display_tz import _argparse_tz


def _cctally():
    """Resolve the current `cctally` module at call-time (spec §5.5)."""
    return sys.modules["cctally"]


def _nonneg_int(raw: str) -> int:
    """argparse `type=` validator for non-negative integer flags (issue #89).

    Used by ``--debug-samples`` so a negative N is rejected at parse time
    rather than silently coerced inside the helper. Raises
    ``argparse.ArgumentTypeError`` so argparse surfaces the message under
    the standard ``argument <flag>:`` prefix.
    """
    try:
        n = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"must be a non-negative integer, got '{raw}'"
        )
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {n}")
    return n


def _positive_int(raw: str) -> int:
    """argparse `type=` validator for a count of one or more (#1278)."""
    if not (raw.isascii() and raw.isdigit() and int(raw) > 0):
        raise argparse.ArgumentTypeError(
            f"must be a positive integer, got '{raw}'")
    return int(raw)


class CLIHelpFormatter(
    argparse.ArgumentDefaultsHelpFormatter,
    argparse.RawDescriptionHelpFormatter,
):
    """Human-friendly formatter for multi-line help and default values."""

    def __init__(self, prog: str, **kwargs: object) -> None:
        kwargs.setdefault("max_help_position", 30)
        super().__init__(prog, **kwargs)  # type: ignore[arg-type]

    def _get_help_string(self, action: argparse.Action) -> "str | None":
        """Never state a default for a required argument.

        CPython 3.13 stopped appending ``(default: ...)`` to a required
        argument's help; 3.11 and 3.12 still append it. Without this the same
        parser prints two different help texts depending on the interpreter,
        so `cctally account attribute --help` renders a meaningless
        ``(default: None)`` under `--since` on the two older versions and the
        goldened help diverges on every lane that is not 3.13. Pinning the
        3.13 rule for every supported version is what makes `--help` a
        property of this program rather than of the interpreter running it.
        """
        if action.required:
            return action.help
        return super()._get_help_string(action)


#: The providers: the root help names them (its label and quick-start
#: examples), each has a command group, and the first one is the default
#: `--source`. No `--source` choice list derives from it: each command takes
#: its own set below (#1144 S1 spec §6.1).
_PHYSICAL_PROVIDER_SOURCES = ("claude", "codex", "antigravity")

#: Per-command `--source` sets (#1144 S1 spec §6.1). A command admits a
#: provider value only in the same change that lands its handler for it;
#: `tests/test_source_aware_cli.py::test_antigravity_admitted_only_where_handled`
#: pins each set against the handlers that serve it.
ANALYTICS_SOURCES = ("claude", "codex", "antigravity", "all")
REPORT_SOURCES = ("claude", "codex", "antigravity", "all")
TRANSCRIPT_SOURCES = ("claude", "codex")
HOOK_SOURCES = ("claude", "codex")
CACHE_SYNC_SOURCES = ("claude", "codex", "antigravity", "all")


#: The leaves of `cctally claude` that are a flat command under another path
#: (#1278): ``{path under claude: flat command}``. Each leaf takes the flat
#: name as its ``command``, which the banners, telemetry, retention and the
#: owner wait key on. The other leaves already carry their flat name.
CLAUDE_FLAT_COMMANDS: "dict[tuple[str, ...], str]" = {
    ("percent-breakdown",): "percent-breakdown",
    ("quota", "forecast"): "forecast",
    ("quota", "blocks"): "five-hour-blocks",
    ("quota", "breakdown"): "five-hour-breakdown",
    ("quota", "reset"): "record-credit",
    ("quota", "rate"): "quota",
}


def resolve_flat_command(argv: "Sequence[str]") -> "str | None":
    """The ``command`` that ``argv`` (without the program name) parses to, for
    a reader that runs before the parser does.

    A path outside ``CLAUDE_FLAT_COMMANDS`` resolves to the word after the
    provider, never to the last one: `codex quota blocks` is not `blocks`."""
    if not argv:
        return None
    if argv[0] not in _PHYSICAL_PROVIDER_SOURCES or len(argv) < 2:
        return argv[0]
    if argv[0] == "claude":
        for size in (2, 1):
            flat = CLAUDE_FLAT_COMMANDS.get(tuple(argv[1:1 + size]))
            if flat is not None:
                return flat
    return argv[1]


def _analytics_source_choices() -> tuple[str, ...]:
    """Return the analytics commands' provider values plus `all`."""
    return ANALYTICS_SOURCES


def _provider_display_names() -> str:
    """Render the canonical physical-provider tuple for user-facing help."""
    labels = tuple(source.title() for source in _PHYSICAL_PROVIDER_SOURCES)
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return " and ".join(labels)
    return f"{', '.join(labels[:-1])}, and {labels[-1]}"


def _argparse_has_arg(parser, option_string: str) -> bool:
    """Return True if ``parser`` already registered ``option_string``."""
    for action in parser._actions:
        if option_string in (action.option_strings or ()):
            return True
    return False


def _neutral_defaults(parser, **dests) -> None:
    """Keep the value of options that a fixed provider's leaf leaves out
    (#1278), so a handler or validator reads the same fields as on the flat
    command. Refuses a destination the parser registers: its own default
    would be replaced without a trace."""
    taken = sorted({a.dest for a in parser._actions} & set(dests))
    if taken:
        raise RuntimeError(
            f"_neutral_defaults: parser {parser.prog!r} registers {taken}")
    parser.set_defaults(**dests)


def _with_xref(description: str, xref: "str | None") -> str:
    """``description`` and, for a second registration, its cross reference."""
    return description if not xref else f"{description.rstrip()}\n\n{xref}"


def _add_tz_arg(parser, *, utc_default: bool = False) -> None:
    """Attach ``--tz``, validated at parse time. ``utc_default``: the command
    prints UTC until the flag or the configuration names a zone (#1278)."""
    parser.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call."
             + (" UTC when neither is set. JSON stays in UTC."
                if utc_default else ""),
    )


def _add_no_color_arg(parser, *, camel_case: bool = False,
                      help_text: "str | None" = None) -> None:
    """Attach ``--no-color``, which the dispatcher applies to the whole
    command (`_lib_fmt.color_disabled`), unless the parser has it already.

    ``camel_case`` adds upstream's ``--noColor`` with the same effect."""
    if not _argparse_has_arg(parser, "--no-color"):
        parser.add_argument(
            "--no-color", action="store_true", dest="no_color",
            help=help_text or "Print without ANSI color. Wins over FORCE_COLOR.",
        )
    if camel_case:
        parser.add_argument(
            "--noColor", action="store_true", dest="no_color",
            help="Compatibility spelling of --no-color.",
        )


def _add_mode_arg(parser, *, noop: bool = False) -> None:
    """Add ccusage's -m/--mode {auto,calculate,display} cost-source flag.

    Standalone (not folded into _add_ccusage_alias_args) so it lands only
    on the six Session-C reporting commands and never collides with
    range-cost, which defines its own -m/--mode.

    noop=True (five-hour-blocks only): the flag is accepted for surface
    parity with `blocks` but does not alter numbers — that command's cost
    is the authoritative materialized five_hour_blocks.total_cost_usd
    computed at record-time (always auto semantics).
    """
    help_real = (
        "Cost source: auto (recorded costUSD when present, else computed), "
        "calculate (always compute from embedded pricing), display "
        "(recorded costUSD only; $0 when absent). Default: auto."
    )
    help_noop = (
        "Accepted for ccusage drop-in compat; no-op here — five-hour-blocks "
        "cost is the authoritative materialized per-block value computed at "
        "record-time. Default: auto."
    )
    parser.add_argument(
        "-m", "--mode",
        default="auto",
        choices=["auto", "calculate", "display"],
        help=help_noop if noop else help_real,
    )


def _add_since_until_args(parser, *, metavar_since, metavar_until,
                          help_since, help_until) -> None:
    """Shared -s/--since -u/--until pair; metavars/help passed verbatim
    per command (the YYYYMMDD vs YYYY-MM-DD drift is data, not unified —
    #279 S6 W3; --help bytes must not move)."""
    parser.add_argument("-s", "--since", default=None,
                        metavar=metavar_since, help=help_since)
    parser.add_argument("-u", "--until", default=None,
                        metavar=metavar_until, help=help_until)


def _add_ccusage_alias_args(parser, *, ansi_emit: bool) -> None:
    """Attach the Session A ccusage alias surface to a Claude-cmd subparser.

    Sibling to ``_add_codex_shared_args`` (declared inside ``build_parser``)
    but tailored for Claude commands. Every flag is guarded with
    ``_argparse_has_arg`` so existing per-parser declarations
    (cache-report's ``--offline``, project / five-hour-blocks / diff's
    ``--no-color``) do NOT cause ``argparse.ArgumentError`` — the helper
    just skips the duplicate. This makes future collisions self-healing
    when a contributor adds a Session A-managed flag directly on a
    subparser.

    Args:
      parser:    the subparser to mutate.
      ansi_emit: ``True`` for project + diff (the 2 real ANSI emitters).
                 ``False`` for the other 8 in-scope cmds. Controls the
                 ``--color`` help text and whether ``--no-color`` is added
                 (with ``ansi_emit=True`` those parsers already declared it
                 themselves).

    Spec §7.1.2 / issue #86 Session A.
    """

    def _maybe_add(opt: str, *args, **kwargs):
        if _argparse_has_arg(parser, opt):
            return
        parser.add_argument(opt, *args, **kwargs)

    def _maybe_add2(opt1: str, opt2: str, *args, **kwargs):
        # Two-form add (short + long) — skip if EITHER is present.
        if _argparse_has_arg(parser, opt1) or _argparse_has_arg(parser, opt2):
            return
        parser.add_argument(opt1, opt2, *args, **kwargs)

    _maybe_add2(
        "-z", "--timezone", default=None, metavar="TZ",
        help="Alias for --tz (drop-in compat with ccusage). When both "
             "are supplied, --tz wins.",
    )
    _maybe_add2(
        "-O", "--offline",
        action=argparse.BooleanOptionalAction, default=False,
        help="Accepted for ccusage drop-in compat; cctally is always offline.",
    )
    _maybe_add(
        "--compact", action="store_true",
        help="Force compact table layout regardless of terminal width.",
    )
    _maybe_add(
        "--config", default=None, metavar="PATH",
        help="Read config from PATH for this invocation only (no "
             "mutation of the default config at "
             "~/.local/share/cctally/config.json). Missing or invalid "
             "PATH errors out with a clear message.",
    )
    _maybe_add2(
        "-d", "--debug", action="store_true",
        help="Emit a stderr 'Pricing Mismatch Debug Report' "
             "(totals + per-model stats + sample discrepancies, "
             "matching ccusage's --debug shape).",
    )
    _maybe_add(
        "--debug-samples", type=_nonneg_int, default=5, metavar="N",
        help="Cap on sample-discrepancy rows in the --debug report "
             "(default 5; N=0 suppresses the sample block; "
             "negatives rejected at parse time).",
    )
    _maybe_add(
        "--single-thread", action="store_true",
        help="Accepted for ccusage drop-in compat; cctally ingestion "
             "is already single-threaded via the session-entry cache.",
    )
    if ansi_emit:
        _maybe_add(
            "--color", action="store_true", default=False,
            help="Force ANSI color output (overrides NO_COLOR env). When "
                 "neither --color nor --no-color is set, color is auto-"
                 "detected from isatty() and NO_COLOR/FORCE_COLOR env.",
        )
        # --no-color already declared on these parsers; do nothing here.
    else:
        # `--color` is no-op-for-compat surface here (spec §7.3): it does
        # not flow through a color resolver. Color (where the renderer emits
        # any) follows the auto-detect — isatty() plus NO_COLOR / FORCE_COLOR
        # env — and `--no-color`, which the dispatcher applies (#1278).
        _maybe_add(
            "--color", action="store_true", default=False,
            help="Accepted for ccusage drop-in compat; does not control "
                 "this command's color. Color auto-detects from isatty() "
                 "and honors NO_COLOR / FORCE_COLOR env; --no-color turns "
                 "it off.",
        )
        _add_no_color_arg(parser)


def _add_codex_shared_args(parser: argparse.ArgumentParser) -> None:
    """Register upstream `ccusage-codex sharedArgs` on a codex subparser.

    Upstream sharedArgs (node_modules/@ccusage/codex/dist/index.js):
      --timezone/-z, --locale/-l, --compact, --color, --noColor,
      --offline/--no-offline.

    Honored here: --timezone (dates + aggregation buckets) and
    --compact (table layout). Accepted-but-no-op (stored on the
    namespace for drop-in parity with upstream scripts): --locale
    (we don't locale-format dates) and --color (color follows the
    terminal and the environment). --noColor is upstream's spelling of
    --no-color, and both turn color off (#1278). --offline is accepted as a no-op too
    (we are always offline); it uses BooleanOptionalAction so
    `--no-offline` also parses cleanly. `-O` is kept as the short
    form for offline for backward compat with earlier builds.
    """
    parser.add_argument(
        "-z", "--timezone", default=None, metavar="TZ",
        help="IANA timezone for date bucketing and Date/Last Activity cells.",
    )
    parser.add_argument(
        "-l", "--locale", default=None, metavar="LOCALE",
        help="Accepted for drop-in compat; no-op (dates are not locale-formatted).",
    )
    parser.add_argument(
        "--compact", action="store_true",
        help="Force compact table layout regardless of terminal width.",
    )
    parser.add_argument(
        "--color", action="store_true",
        help="Accepted for drop-in compat; no effect. Color auto-detects from "
             "isatty() and honors NO_COLOR / FORCE_COLOR env; --no-color "
             "turns it off.",
    )
    _add_no_color_arg(parser, camel_case=True)
    parser.add_argument(
        "-O", "--offline", action=argparse.BooleanOptionalAction, default=False,
        help="Accepted for drop-in compat with ccusage-codex; we are always offline.",
    )
    parser.add_argument(
        "--speed", choices=("auto", "standard", "fast"), default="auto",
        help="Codex pricing tier. auto (default) uses each request's recorded "
             "thread setting, with base pricing for unknown tiers. fast or "
             "standard applies one price tier to the entire report.",
    )
    parser.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. Overrides "
             "config display.tz for this call. Takes precedence over "
             "upstream's --timezone for drop-in parity.",
    )
    # Issue #92: codex parity for the #89 --debug surface. Codex JSONL
    # has no recorded costUSD to diff against, so the report is the
    # codex variant ("Codex Pricing Debug Report": totals + top-N
    # highest computed-cost entries), wired via
    # _emit_codex_debug_samples_if_set in each cmd_codex_* body.
    parser.add_argument(
        "-d", "--debug", action="store_true",
        help="Emit a stderr 'Codex Pricing Debug Report' (totals + "
             "the N highest computed-cost sample entries).",
    )
    parser.add_argument(
        "--debug-samples", type=_nonneg_int, default=5, metavar="N",
        help="Cap on top-entry sample rows in the --debug report "
             "(default 5; N=0 suppresses the sample block; "
             "negatives rejected at parse time).",
    )


def _add_source_args(
    parser: argparse.ArgumentParser, *, sources: tuple[str, ...],
    fixed_source: str | None = None, speed: bool = False,
) -> None:
    """Attach the source selector or pin a nested provider alias.

    ``sources`` is the command's own set (``ANALYTICS_SOURCES`` or
    ``REPORT_SOURCES``); a fixed provider alias must name a provider in it.
    """
    if fixed_source is None:
        parser.add_argument(
            "--source", choices=sources,
            default=_PHYSICAL_PROVIDER_SOURCES[0],
            help="Analytics provider.",
        )
    else:
        if fixed_source == "all" or fixed_source not in sources:
            raise ValueError(f"unsupported fixed source {fixed_source!r}")
        parser.set_defaults(source=fixed_source)
    # `--speed` is the Codex pricing tier, so a leaf fixed to another provider
    # leaves it out (§6.9, #1278).
    if speed and fixed_source not in (None, "codex"):
        _neutral_defaults(parser, speed="auto")
    elif speed:
        parser.add_argument(
            "--speed", choices=("auto", "standard", "fast"), default="auto",
            help="Codex pricing tier for Codex and all-source requests.",
        )


def _add_account_arg(
    parser: argparse.ArgumentParser, *, full_key_first: bool = False,
) -> None:
    """Attach the ``--account <ref>`` render filter (#341, spec §3).

    Default ``None`` -> the merged view, byte-identical to today (R8). The ref is
    resolved at command time via ``_cctally_account.resolve_account_filter``
    (case-insensitive label -> email -> unique key-prefix; ``unattributed``
    accepted literally; ambiguous/unknown -> exit 2). Idempotent per parser.
    ``full_key_first``: the command tries an exact full key before a label."""
    parser.add_argument(
        "--account", metavar="REF", default=None,
        help="Scope output to one account ("
             + ("full account key first, then " if full_key_first else "")
             + "label / email / account-key prefix / "
             "'unattributed'). Ambiguous or unknown ref exits 2.",
    )


def _add_analytics_account_arg(parser, *, fixed_source: "str | None",
                               accounts: "tuple[str | None, ...]") -> None:
    """``--account`` on an analytics command, left out (#1278) under a
    provider outside ``accounts``, whose accounts the command cannot select."""
    if fixed_source in accounts:
        _add_account_arg(parser)
    else:
        _neutral_defaults(parser, account=None)


def _add_no_projects_arg(parser) -> None:
    """``--reveal-projects`` on a shareable report that names no projects
    (#1278), so every shareable command takes the same flags."""
    parser.add_argument(
        "--reveal-projects", action="store_true", dest="reveal_projects",
        help="Accepted as on every command with --format. This report names no "
             "projects.")


def _add_session_args(parser, *, id_help: str) -> None:
    """The row options of a Codex or Antigravity `session` leaf (#1278)."""
    parser.add_argument(
        "-b", "--breakdown", action="store_true",
        help="Show per-model sub-rows in the terminal table.")
    parser.add_argument(
        "-i", "--id", default=None, metavar="SESSION_ID", dest="id",
        help=f"Show only this session: an exact {id_help}. An unknown id gives "
             "the empty report.")
    parser.add_argument(
        "--top-n", type=_positive_int, default=None, dest="top_n", metavar="N",
        help="In --format output, show only the N most expensive sessions, with "
             "the totals of those; without it, all of them. No effect on terminal "
             "or JSON output.")


def _add_share_args(
    parser, *, has_status_line: bool = False, json_dest: str = "json",
) -> None:
    """Attach shareable-reports flags + format/json mutex to a subparser.

    Idempotent — call exactly once per subparser. Caller MUST remove any
    pre-existing ``--json`` (and ``--status-line`` for forecast) from the
    subparser before invoking this helper, so the mutex group owns those
    flags. Raises ``RuntimeError`` on contract violation — surfaces at
    parser-build time (i.e., on every CLI invocation, including ``--help``)
    instead of at the user invocation that hits the unguarded
    ``--format --json`` combo. The prior shape silently skipped re-adding,
    leaving the mutex unenforced for any future 9th share-enabled subparser
    whose existing ``--json`` was accidentally left in place.
    """
    if _argparse_has_arg(parser, "--json"):
        raise RuntimeError(
            f"_add_share_args: parser {parser.prog!r} already has --json; "
            "remove it before calling _add_share_args so mutex applies"
        )
    if has_status_line and _argparse_has_arg(parser, "--status-line"):
        raise RuntimeError(
            f"_add_share_args: parser {parser.prog!r} already has --status-line; "
            "remove it before calling _add_share_args(has_status_line=True)"
        )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--format", choices=("md", "html", "svg"),
        help="Render output as shareable markdown, self-contained HTML, or SVG. "
             "Default destination: md->stdout, html/svg->~/Downloads file.")
    output_group.add_argument(
        "--json", action="store_true", dest=json_dest,
        help="Emit machine-readable JSON; suppresses terminal render.")
    if has_status_line:
        output_group.add_argument(
            "--status-line", action="store_true", dest="status_line",
            help="Emit one-line compact string for status-line injection.")

    parser.add_argument(
        "--theme", choices=("light", "dark"), default="light",
        help="Color theme for HTML/SVG (default: light). No-op for markdown.")
    parser.add_argument(
        "--no-branding", action="store_true", dest="no_branding",
        help="Strip the 'Generated by cctally' footer from --format output.")
    parser.add_argument(
        "--output", metavar="PATH",
        help="Write --format output to PATH instead of the default destination "
             "(stdout for md; ~/Downloads/cctally-<cmd>-<utcdate>.<ext> for html/svg). "
             "Use '-' for stdout.")
    parser.add_argument(
        "--copy", action="store_true",
        help="Pipe --format md output to clipboard (pbcopy/xclip/clip). "
             "Rejected for html/svg.")
    parser.add_argument(
        "--open", action="store_true", dest="open_after_write",
        help="After writing --format html/svg to a file, open it in the default app. "
             "Rejected for md.")


def _share_validate_args(args) -> None:
    """Reject share flag combinations BEFORE any DB / sync / render work.

    Two layers of validation:

    1. Share-only flags (``--output``, ``--copy``, ``--open``) require
       ``--format``. Silent dropping trains users to assume the file
       was written.

    2. Destination-shape combinations (``--copy`` + ``--output``,
       ``--copy`` + non-md, ``--open`` + md, ``--open`` + ``--output -``).
       These were previously caught only inside ``_resolve_destination``
       / ``_share_render_and_emit`` — i.e. AFTER ``--sync-current`` had
       already mutated the DB and the snapshot had been built. Surfacing
       them at validation time means an exit-2 flag-shape error never
       triggers side effects.

    Exit 2 with a stderr message naming the offending combo so the
    failure is loud and scriptable. Idempotent; safe to call from every
    share-enabled subcommand before the ``--format`` gate. Existing
    late checks in ``_resolve_destination`` / ``_share_render_and_emit``
    are kept as defense-in-depth for any future caller that bypasses
    this helper.
    """
    if not getattr(args, "format", None):
        offenders = []
        if getattr(args, "output", None):
            offenders.append("--output")
        if getattr(args, "copy", False):
            offenders.append("--copy")
        if getattr(args, "open_after_write", False):
            offenders.append("--open")
        if not offenders:
            return
        verb = "requires" if len(offenders) == 1 else "require"
        sys.stderr.write(
            f"cctally: {', '.join(offenders)} {verb} --format\n"
        )
        sys.exit(2)

    # --format is set — validate destination-shape combos.
    fmt = args.format
    copy = getattr(args, "copy", False)
    output = getattr(args, "output", None)
    open_after_write = getattr(args, "open_after_write", False)

    if copy and output is not None:
        # Mutex: a clipboard destination by definition has no path.
        sys.stderr.write(
            "cctally: --copy is mutually exclusive with --output\n"
        )
        sys.exit(2)
    if copy and fmt != "md":
        sys.stderr.write(
            "cctally: --copy is only valid with --format md\n"
        )
        sys.exit(2)
    if open_after_write and fmt == "md":
        sys.stderr.write(
            "cctally: --open is only valid with --format html or --format svg\n"
        )
        sys.exit(2)
    if open_after_write and output == "-":
        # Open-after-write to stdout has no file to launch — was a silent
        # no-op pre-fix; now an explicit exit 2 so users notice.
        sys.stderr.write(
            "cctally: --open is incompatible with --output - (no file to open)\n"
        )
        sys.exit(2)


def _build_daily_parser(subparsers, name, *, help_text, xref):
    """Build the `daily` leaf parser (issue #86 Session B; routes to cmd_daily).

    Build-once, register-twice: this body is the verbatim former inline `daily`
    construction, parameterized only by `name`, the parent-list `help_text`, and
    the `xref` appended to `description` (renders on `cctally <name> --help`).
    """
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show usage grouped by date, matching upstream ccusage daily output."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally daily --since 20260414
              cctally daily --since 20260410 --until 20260416
              cctally daily --since 20260414 --breakdown
              cctally daily --since 20260414 --json
              cctally daily --order desc
              cctally daily --instances
              cctally daily -i --project-aliases repos=Repos
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYYMMDD", metavar_until="YYYYMMDD",
        help_since="Filter from date (inclusive).",
        help_until="Filter until date (inclusive).")
    p.add_argument(
        "-b", "--breakdown",
        action="store_true",
        help="Show per-model cost breakdown sub-rows.",
    )
    p.add_argument(
        "-o", "--order",
        choices=("asc", "desc"),
        default="asc",
        help="Sort direction by date (default: asc).",
    )
    p.add_argument(
        "--reveal-projects",
        action="store_true",
        dest="reveal_projects",
        help="In --format output, show real project basenames instead of "
             "the default project-1, project-2, ... anonymization.",
    )
    p.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    p.add_argument(
        "-i", "--instances",
        action="store_true",
        default=False,
        help="Group the report by project (git-root).",
    )
    p.add_argument(
        "-p", "--project",
        action="append",
        default=None,
        metavar="PATTERN",
        help="Filter to projects matching PATTERN (substring of the project "
             "label or path; repeatable, OR semantics).",
    )
    p.add_argument(
        "--project-aliases",
        dest="project_aliases",
        default=None,
        metavar="PAIRS",
        help="Comma-separated key=Label pairs overriding project display "
             "labels (e.g. cctally-dev=Tracker). Display-only.",
    )
    _add_ccusage_alias_args(p, ansi_emit=False)
    _add_mode_arg(p)
    _add_share_args(p)
    _add_account_arg(p)
    p.set_defaults(func=c.cmd_daily)
    return p


def _build_monthly_parser(subparsers, name, *, help_text, xref):
    """Build the `monthly` leaf parser (issue #86 Session B; routes to cmd_monthly)."""
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show usage grouped by calendar month, matching upstream ccusage monthly output."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally monthly --since 20260101
              cctally monthly --since 20260101 --until 20260331
              cctally monthly --since 20260101 --breakdown
              cctally monthly --since 20260101 --json
              cctally monthly --order desc
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYYMMDD", metavar_until="YYYYMMDD",
        help_since="Filter from date (inclusive).",
        help_until="Filter until date (inclusive).")
    p.add_argument(
        "-b", "--breakdown",
        action="store_true",
        help="Show per-model cost breakdown sub-rows.",
    )
    p.add_argument(
        "-o", "--order",
        choices=("asc", "desc"),
        default="asc",
        help="Sort direction by month (default: asc).",
    )
    p.add_argument(
        "--reveal-projects",
        action="store_true",
        dest="reveal_projects",
        help="In --format output, show real project basenames instead of "
             "the default project-1, project-2, ... anonymization.",
    )
    p.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    _add_ccusage_alias_args(p, ansi_emit=False)
    _add_mode_arg(p)
    _add_share_args(p)
    _add_account_arg(p)
    p.set_defaults(func=c.cmd_monthly)
    return p


def _add_calendar_weeks_arg(parser) -> None:
    """Attach `--calendar-weeks`, one flag for every weekly command (#1267)."""
    parser.add_argument(
        "--calendar-weeks", dest="calendar_weeks", action="store_true",
        help="Show calendar weeks instead of quota weeks.")


def _build_weekly_parser(subparsers, name, *, help_text, xref):
    """Build the `weekly` leaf parser (issue #86 Session B; routes to cmd_weekly)."""
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show Claude usage grouped by subscription week. Boundaries are anchored "
                    "to weekly_usage_snapshots.week_start_at with 7-day-cadence extrapolation "
                    "for pre-snapshot history. Columns extend daily/monthly's set with Used % "
                    "and $/1%."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally weekly
              cctally weekly --since 20260101
              cctally weekly --breakdown
              cctally weekly --json
              cctally weekly --order desc
              cctally weekly --calendar-weeks
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYYMMDD", metavar_until="YYYYMMDD",
        help_since="Filter from date (inclusive).",
        help_until="Filter until date (inclusive).")
    p.add_argument("-b", "--breakdown", action="store_true",
                   help="Show per-model cost breakdown sub-rows.")
    p.add_argument("-o", "--order", choices=("asc", "desc"), default="asc",
                   help="Sort direction by week (default: asc).")
    _add_calendar_weeks_arg(p)
    p.add_argument("--reveal-projects", action="store_true", dest="reveal_projects",
                   help="In --format output, show real project basenames instead of "
                        "the default project-1, project-2, ... anonymization.")
    p.add_argument("--tz", default=None, type=_argparse_tz, metavar="TZ",
                   help="Display timezone: local, utc, or IANA name. "
                        "Overrides config display.tz for this call.")
    _add_ccusage_alias_args(p, ansi_emit=False)
    _add_mode_arg(p)
    _add_share_args(p)
    _add_account_arg(p)
    p.set_defaults(func=c.cmd_weekly)
    return p


def _build_session_parser(subparsers, name, *, help_text, xref):
    """Build the `session` leaf parser (issue #86 Session B; routes to cmd_session)."""
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show Claude usage grouped by JSONL sessionId. Resumed sessions (same "
                    "sessionId across multiple files) collapse into one row. 11-column "
                    "layout paralleling codex-session."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally session
              cctally session --since 20260401
              cctally session --since 20260401 --breakdown
              cctally session --json
              cctally session --order desc
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYYMMDD", metavar_until="YYYYMMDD",
        help_since="Filter from date (inclusive).",
        help_until="Filter until date (inclusive).")
    p.add_argument("-b", "--breakdown", action="store_true",
                   help="Show per-model cost breakdown sub-rows.")
    p.add_argument("-o", "--order", choices=("asc", "desc"), default="asc",
                   help="Sort direction by last activity (default: asc — earliest first).")
    p.add_argument("--reveal-projects", action="store_true", dest="reveal_projects",
                   help="In --format output, show real project basenames instead of "
                        "the default project-1, project-2, ... anonymization.")
    p.add_argument("--top-n", type=int, default=15, dest="top_n",
                   metavar="N",
                   help="In --format output, cap rows to top N by cost (default: 15). "
                        "Must be >= 1; values above 50 emit a readability warning. "
                        "Has no effect on terminal/JSON output.")
    p.add_argument("--tz", default=None, type=_argparse_tz, metavar="TZ",
                   help="Display timezone: local, utc, or IANA name. "
                        "Overrides config display.tz for this call.")
    p.add_argument(
        "-i", "--id", default=None, metavar="SESSION_ID", dest="id",
        help="Filter to a single session by exact-string sessionId. "
             "Match is against the post-resume-merge id (sessions "
             "resumed across multiple JSONL files collapse to one id). "
             "Unknown id → exit 0 with the empty-render branch.",
    )
    _add_ccusage_alias_args(p, ansi_emit=False)
    _add_mode_arg(p)
    _add_share_args(p)
    _add_account_arg(p)
    p.set_defaults(func=c.cmd_session)
    return p


def _build_blocks_parser(subparsers, name, *, help_text, xref):
    """Build the `blocks` leaf parser (issue #86 Session B; routes to cmd_blocks).

    Note: `blocks` intentionally has NO `_add_share_args` (matches the former
    inline block — it is not part of the shareable-output flag surface).
    """
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show usage grouped by 5-hour session blocks, matching upstream ccusage blocks output."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally blocks --since 20260414
              cctally blocks --since 20260410 --until 20260416
              cctally blocks --since 20260414 --breakdown
              cctally blocks --since 20260414 --json
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYYMMDD", metavar_until="YYYYMMDD",
        help_since="Filter from date (inclusive).",
        help_until="Filter until date (inclusive).")
    p.add_argument(
        "-b", "--breakdown",
        action="store_true",
        help="Show per-model cost breakdown.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        dest="json",
        help="Output JSON matching upstream ccusage blocks format.",
    )
    p.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    p.add_argument(
        "-a", "--active", action="store_true",
        help="Show only the active block, with burn-rate + projection "
             "(ccusage drop-in).",
    )
    p.add_argument(
        "-r", "--recent", action="store_true",
        help="Show only blocks from the last 3 days (plus the active block).",
    )
    p.add_argument(
        "-t", "--token-limit", dest="token_limit", default=None,
        metavar="N|max",
        help="Token limit for the quota %% column / projection warnings. "
             "An integer, or 'max' (default) to derive from the largest "
             "completed block.",
    )
    p.add_argument(
        "-n", "--session-length", dest="session_length", type=float,
        default=5.0, metavar="N",
        help="Accepted for ccusage drop-in compat; no-op — cctally blocks "
             "follow Anthropic's real 5-hour resets and are not re-sizable. "
             "A value <= 0 is rejected.",
    )
    _add_ccusage_alias_args(p, ansi_emit=False)
    _add_mode_arg(p)
    p.set_defaults(func=c.cmd_blocks)
    return p


def _build_statusline_parser(subparsers, name, *, help_text, xref):
    """Build the `statusline` (or `claude statusline`) leaf parser.

    Registered TWICE per the Session B build-once register-twice pattern:
    once on the flat ``cctally statusline`` subparser, once under the
    nested ``cctally claude statusline`` subgroup. Output is byte-identical
    between the two forms; only ``--help`` text differs (the ``xref``
    paragraph appended to ``description``).
    """
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=(
            "Display a compact one-line status for Claude Code hooks "
            "(ccusage drop-in + cctally extensions).\n\n" + xref
        ),
    )
    # ccusage-shape flags
    p.add_argument(
        "-B", "--visual-burn-rate",
        dest="visual_burn_rate",
        default=None,
        choices=["off", "emoji", "text", "emoji-text"],
        help="Burn-rate visualization (default: off; config key "
             "statusline.visual_burn_rate).",
    )
    # NOTE: `ccusage` is intentionally NOT in `choices=` so it doesn't
    # appear in `--help` advertised options. Argparse runs the `choices`
    # check BEFORE the action's `__call__`, so we cannot list `ccusage`
    # in `choices=` AND catch it in the action. Instead we omit `choices=`
    # entirely, manually validate inside the action, and re-raise the
    # spec's rename hint via `parser.error` for `ccusage` specifically.
    # Help text below hardcodes the legal set so users still see it in
    # `--help`. A typo like `ccussage` falls through to a standard
    # argparse-style "invalid choice" error from `parser.error`.
    class _CostSourceAction(argparse.Action):
        _ACCEPTED = ("auto", "cctally", "cc", "both")
        _RENAMED = "ccusage"

        def __call__(self, parser, namespace, values, option_string=None):
            if values == self._RENAMED:
                parser.error(
                    f"argument {option_string}: invalid choice: "
                    f"{values!r} — cctally renamed it; try "
                    f"--cost-source cctally"
                )
            if values not in self._ACCEPTED:
                parser.error(
                    f"argument {option_string}: invalid choice: "
                    f"{values!r} (choose from "
                    + ", ".join(repr(c) for c in self._ACCEPTED)
                    + ")"
                )
            setattr(namespace, self.dest, values)

    p.add_argument(
        "--cost-source",
        dest="cost_source",
        default=None,
        action=_CostSourceAction,
        metavar="{auto,cctally,cc,both}",
        help="Session cost source (default: auto; config key "
             "statusline.cost_source). Note: 'ccusage' errors with a "
             "rename hint — use 'cctally' instead.",
    )
    p.add_argument(
        "--cache",
        dest="cache",
        action="store_true",
        default=None,
        help="Accepted for ccusage drop-in compat; cctally renders from "
             "cache.db directly without an extra output cache.",
    )
    p.add_argument(
        "--no-cache",
        dest="cache",
        action="store_false",
        help="(no-op alias)",
    )
    p.add_argument(
        "--refresh-interval",
        dest="refresh_interval",
        default=1,
        type=int,
        metavar="N",
        help="(no-op alias) Accepted for ccusage drop-in compat.",
    )
    p.add_argument(
        "--context-low-threshold",
        dest="context_low_threshold",
        default=50,
        type=int,
        metavar="N",
        help="Below this %% → segment 4 green (default: 50, 0-100).",
    )
    p.add_argument(
        "--context-medium-threshold",
        dest="context_medium_threshold",
        default=80,
        type=int,
        metavar="N",
        help="Below this %% → segment 4 yellow; else red (default: 80, 0-100).",
    )
    p.add_argument(
        "-z", "--timezone",
        dest="timezone",
        default=None,
        metavar="TZ",
        help="Display tz (IANA) for `today` calendar day. Overrides "
             "display.tz config.",
    )
    p.add_argument(
        "-O", "--offline",
        dest="offline",
        action="store_true",
        default=True,
        help="(no-op alias) cctally is always offline.",
    )
    p.add_argument(
        "--no-offline",
        dest="offline",
        action="store_false",
        help="(no-op alias)",
    )
    p.add_argument(
        "--color",
        dest="color",
        action="store_true",
        default=None,
        help="Force ANSI colors on (default: auto via NO_COLOR + TTY).",
    )
    p.add_argument(
        "--no-color",
        dest="color",
        action="store_false",
        help="Force ANSI colors off.",
    )
    p.add_argument(
        "--cctally-extensions",
        dest="cctally_extensions",
        action="store_true",
        default=None,
        help="Append cctally 5h%%/7d%% segment (default: on; config key "
             "statusline.cctally_extensions).",
    )
    p.add_argument(
        "--no-cctally-extensions",
        dest="cctally_extensions",
        action="store_false",
        help="Suppress cctally 5h%%/7d%% segment.",
    )
    p.add_argument(
        "--usage-only",
        dest="usage_only",
        action="store_true",
        default=None,
        help="Render only subscription usage percentages, e.g. "
             "`5h 36%% · 7d 35%%` (config key statusline.usage_only).",
    )
    p.add_argument(
        "--no-usage-only",
        dest="usage_only",
        action="store_false",
        help="Render the full statusline even when statusline.usage_only "
             "is enabled in config.",
    )
    p.add_argument(
        "--config",
        dest="config",
        default=None,
        metavar="PATH",
        help="Read config from PATH for this invocation only (no "
             "mutation of the default config). Missing/invalid PATH "
             "exits 2.",
    )
    p.add_argument(
        "--single-thread",
        dest="single_thread",
        action="store_true",
        help="(no-op alias) cctally is always single-threaded via the "
             "session-entry cache.",
    )
    p.add_argument(
        "-d", "--debug",
        dest="debug",
        action="store_true",
        help="Emit pricing-mismatch / config diagnostics on stderr.",
    )
    p.set_defaults(func=c.cmd_statusline, command=name)
    return p


def _build_codex_daily_parser(subparsers, name, *, help_text, xref):
    """Build the `codex-daily` leaf parser (issue #86 Session B; routes to cmd_codex_daily)."""
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show Codex usage grouped by date, matching upstream ccusage-codex daily output."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally codex-daily --since 20260401
              cctally codex-daily --since 20260401 --breakdown
              cctally codex-daily --since 20260401 --json
              cctally codex-daily --order desc
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYY-MM-DD", metavar_until="YYYY-MM-DD",
        help_since="Filter from date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).",
        help_until="Filter until date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).")
    p.add_argument("-b", "--breakdown", action="store_true",
                   help="Show per-model cost breakdown sub-rows.")
    p.add_argument("-o", "--order", choices=("asc", "desc"), default="asc",
                   help="Sort direction by date (default: asc).")
    _add_codex_shared_args(p)
    p.add_argument("--config", default=None, metavar="PATH",
                   help="Read configuration from PATH without writing it.")
    _add_account_arg(p, full_key_first=True)
    _add_no_projects_arg(p)
    _add_share_args(p)
    p.set_defaults(func=c.cmd_codex_daily)
    return p


def _build_codex_monthly_parser(subparsers, name, *, help_text, xref):
    """Build the `codex-monthly` leaf parser (issue #86 Session B; routes to cmd_codex_monthly)."""
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show Codex usage grouped by calendar month, matching upstream ccusage-codex monthly output."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally codex-monthly --since 20260101
              cctally codex-monthly --breakdown
              cctally codex-monthly --json
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYY-MM-DD", metavar_until="YYYY-MM-DD",
        help_since="Filter from date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).",
        help_until="Filter until date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).")
    p.add_argument("-b", "--breakdown", action="store_true",
                   help="Show per-model cost breakdown sub-rows.")
    p.add_argument("-o", "--order", choices=("asc", "desc"), default="asc",
                   help="Sort direction by month (default: asc).")
    _add_codex_shared_args(p)
    p.add_argument("--config", default=None, metavar="PATH",
                   help="Read configuration from PATH without writing it.")
    _add_account_arg(p, full_key_first=True)
    _add_no_projects_arg(p)
    _add_share_args(p)
    p.set_defaults(func=c.cmd_codex_monthly)
    return p


def _build_codex_weekly_parser(subparsers, name, *, help_text, xref):
    """Build the `codex-weekly` leaf parser (issue #86 Session B; routes to cmd_codex_weekly)."""
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show Codex usage grouped by 7-day quota week, from one reset to the next, "
                    "with the percent used and the cost of one percent. With --calendar-weeks "
                    "the week-start day is read from config.json "
                    "(collector.week_start, Monday default). Not a ccusage-codex drop-in — "
                    "upstream has no `codex weekly` command."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally codex-weekly
              cctally codex-weekly --since 20260301
              cctally codex-weekly --breakdown
              cctally codex-weekly --json
              cctally codex-weekly --order desc
              cctally codex-weekly --calendar-weeks
              cctally codex-weekly --current-window
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYY-MM-DD", metavar_until="YYYY-MM-DD",
        help_since="Filter from date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).",
        help_until="Filter until date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).")
    p.add_argument("-b", "--breakdown", action="store_true",
                   help="Show per-model cost breakdown sub-rows.")
    p.add_argument("-o", "--order", choices=("asc", "desc"), default="asc",
                   help="Sort direction by week (default: asc).")
    _add_codex_shared_args(p)
    p.add_argument("--config", default=None, metavar="PATH",
                   help="Read configuration from PATH without writing it.")
    p.add_argument(
        "--current-window", dest="current_window", action="store_true",
        help="Report the current Codex 7-day quota window, from its start "
             "until now, instead of all weeks.")
    _add_calendar_weeks_arg(p)
    _add_codex_quota_selector_args(p)
    _add_account_arg(p, full_key_first=True)
    _add_no_projects_arg(p)
    _add_share_args(p)
    p.set_defaults(func=c.cmd_codex_weekly)
    return p


def _build_codex_session_parser(subparsers, name, *, help_text, xref):
    """Build the `codex-session` leaf parser (issue #86 Session B; routes to cmd_codex_session)."""
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Show Codex usage grouped by session, matching upstream ccusage-codex session output."
                    "\n\n" + xref,
        epilog=textwrap.dedent("""\
            Examples:
              cctally codex-session
              cctally codex-session --since 20260401
              cctally codex-session --json
        """),
    )
    _add_since_until_args(
        p, metavar_since="YYYY-MM-DD", metavar_until="YYYY-MM-DD",
        help_since="Filter from date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).",
        help_until="Filter until date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).")
    p.add_argument("-o", "--order", choices=("asc", "desc"), default="asc",
                   help="Sort direction by last activity (default: asc — earliest first).")
    _add_codex_shared_args(p)
    p.add_argument("--config", default=None, metavar="PATH",
                   help="Read configuration from PATH without writing it.")
    _add_session_args(p, id_help="session UUID, or the sessionId of --json")
    _add_account_arg(p, full_key_first=True)
    _add_no_projects_arg(p)
    _add_share_args(p)
    p.set_defaults(func=c.cmd_codex_session)
    return p


def _add_codex_quota_selector_args(parser) -> None:
    """Attach the exact native-quota selectors (``--root-key``/``--limit-key``),
    shared by the quota leaves, `codex percent-breakdown` and
    `codex weekly`."""
    parser.add_argument(
        "--root-key", dest="root_key", metavar="FULL_SOURCE_ROOT_KEY",
        help="Exact case-sensitive sourceRootKey selector (no prefix matching).",
    )
    parser.add_argument(
        "--limit-key", dest="limit_key", metavar="FULL_LOGICAL_LIMIT_KEY",
        help="Exact case-sensitive logicalLimitKey selector (no prefix matching).",
    )


def _add_codex_quota_common_args(parser, *, sync_by_default: bool = True) -> None:
    """Attach the shared exact-selector/reporting surface for native quotas."""
    _add_codex_quota_selector_args(parser)
    _add_no_color_arg(parser)
    if sync_by_default:
        parser.add_argument(
            "--no-sync", action="store_true",
            help="Read retained local-rollout quota evidence without a Codex cache sync.",
        )
        _add_tz_arg(parser, utc_default=True)
    else:
        parser.add_argument(
            "--sync", action="store_true",
            help="Refresh retained Codex evidence before reading the materialized projection.",
        )
    parser.add_argument(
        "--config", default=None, metavar="PATH",
        help="Read display settings from PATH for this invocation only.",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Emit stamped schemaVersion:1 JSON.",
    )
    # #341 --account: scope the native quota views to one Codex account
    # (provider="codex"). Shared by all 5 quota leaves via this chokepoint, and
    # by `codex percent-breakdown`, the one without a default sync.
    _add_account_arg(parser, full_key_first=not sync_by_default)


def _add_quota_window_args(parser, reset_help: str) -> None:
    """The two ways to name the window of a `quota breakdown`, one of which
    is required (#1278)."""
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument(
        "--reset-at", default=None, metavar="ISO-8601", help=reset_help)
    window.add_argument(
        "--ago", default=None, type=_nonneg_int, metavar="N",
        help="Count back through the windows that `quota blocks` shows: 0 is "
             "the newest, 1 the one before it.")


def _build_codex_quota_parser(subparsers, name, *, help_text, xref=None):
    """Build canonical `cctally codex quota …` leaves (issue #294 S2)."""
    c = _cctally()
    quota = subparsers.add_parser(
        name, help=help_text, formatter_class=CLIHelpFormatter,
        description=(
            "Native Codex quota history, current status, forecast, reset blocks, "
            "and percent-crossing breakdowns. Each window remains root-qualified; "
            "independent percentages are never combined."
        ),
    )
    leaves = quota.add_subparsers(dest="quota_command", required=True, metavar="<command>")

    history = leaves.add_parser("history", help="Show physical local-rollout quota history",
                               formatter_class=CLIHelpFormatter)
    _add_since_until_args(
        history, metavar_since="DATE_OR_ISO", metavar_until="DATE_OR_ISO",
        help_since="Inclusive start; date-only is read in --tz, else in display.tz.",
        help_until="Exclusive end; date-only is read in --tz, else in display.tz.",
    )
    _add_codex_quota_common_args(history)
    history.set_defaults(func=c.cmd_codex_quota_history)

    statusline = leaves.add_parser("statusline", help="Show one native status segment per quota identity",
                                  formatter_class=CLIHelpFormatter)
    statusline.add_argument(
        "--as-of", default=None, metavar="ISO-8601",
        help="Interpret retained local evidence at this instant (naive means UTC).",
    )
    _add_codex_quota_common_args(statusline)
    statusline.set_defaults(func=c.cmd_codex_quota_statusline)

    forecast = leaves.add_parser("forecast", help="Forecast each native quota reset window",
                                formatter_class=CLIHelpFormatter)
    forecast.add_argument(
        "--as-of", default=None, metavar="ISO-8601",
        help="Forecast at this instant (naive means UTC).",
    )
    _add_codex_quota_common_args(forecast)
    forecast.set_defaults(func=c.cmd_codex_quota_forecast)

    blocks = leaves.add_parser("blocks", help="Show native reset blocks",
                               formatter_class=CLIHelpFormatter)
    _add_since_until_args(
        blocks, metavar_since="DATE_OR_ISO", metavar_until="DATE_OR_ISO",
        help_since="Inclusive start; date-only is read in --tz, else in display.tz.",
        help_until="Exclusive end; date-only is read in --tz, else in display.tz.",
    )
    _add_codex_quota_common_args(blocks)
    blocks.set_defaults(func=c.cmd_codex_quota_blocks)

    breakdown = leaves.add_parser("breakdown", help="Correlate one native block's percent crossings",
                                  formatter_class=CLIHelpFormatter)
    _add_quota_window_args(
        breakdown,
        "Exact block reset timestamp, as `quota blocks` prints it; date-only is "
        "rejected and naive means UTC. In UTC a fraction of a second is not "
        "printed: choose such a window with --ago.")
    breakdown.add_argument(
        "--speed", choices=("auto", "standard", "fast"), default="auto",
        help="Codex pricing tier for query-time cost correlation (default: auto).",
    )
    _add_codex_quota_common_args(breakdown)
    breakdown.set_defaults(func=c.cmd_codex_quota_breakdown)
    return quota


def _build_codex_percent_breakdown_parser(subparsers, name, *, help_text, xref=None):
    """Build the current native seven-day Codex milestone view."""
    c = _cctally()
    parser = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            """\
            Show cumulative and marginal Codex cost at each integer percent
            threshold for one native 7-day quota cycle, using the same terminal
            design as `cctally percent-breakdown`.
            """
        ),
        epilog=textwrap.dedent(
            """\
            Examples:
              cctally codex percent-breakdown
              cctally codex percent-breakdown --root-key <key> --limit-key <key>
              cctally codex percent-breakdown --reset-at 2026-07-15T15:00:00Z
            """
        ),
    )
    parser.add_argument(
        "--reset-at", default=None, metavar="ISO-8601",
        help="Exact retained 7-day reset timestamp. Defaults to the open cycle.",
    )
    parser.add_argument(
        "--speed", choices=("auto", "standard", "fast"), default="auto",
        help="Codex pricing tier for query-time cost correlation (default: auto).",
    )
    _add_codex_quota_common_args(parser, sync_by_default=False)
    parser.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. Overrides config display.tz.",
    )
    parser.set_defaults(func=c.cmd_codex_percent_breakdown)
    return parser


def _build_sync_week_parser(subparsers, name, *, help_text, xref=None):
    """Build the `sync-week` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block with
    call-time `c = _cctally()` binding.
    """
    c = _cctally()
    py = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Compute and store weekly cost (USD) for a selected week window.

                    Week selection priority:
                      1) Explicit --week-start/--week-end (date based)
                      2) Latest usage snapshot weekStartAt/weekEndAt (hour-accurate)
                      3) Current week from configured week-start rule
                    """
                ),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally sync-week
                      cctally sync-week --week-start 2026-02-05 --week-end 2026-02-12
                      cctally sync-week --mode calculate --offline --json
                    """
                ),
    )
    py.add_argument(
        "--week-start",
        default=None,
        metavar="YYYY-MM-DD",
        help="Explicit week start date. If --week-end is omitted, uses start + 6 days.",
    )
    py.add_argument(
        "--week-end",
        default=None,
        metavar="YYYY-MM-DD",
        help="Explicit week end date (inclusive date for custom windows).",
    )
    py.add_argument(
        "--week-start-name",
        default=None,
        choices=list(WEEKDAY_MAP.keys()),
        help="Week-start day used when explicit/custom boundaries are not available.",
    )
    py.add_argument(
        "--mode",
        default="auto",
        choices=["auto", "calculate", "display"],
        help="Cost calculation mode: auto, calculate, or display.",
    )
    py.add_argument(
        "--offline",
        action="store_true",
        help="Use embedded pricing data (no-op, always used).",
    )
    py.add_argument(
        "--project",
        default=None,
        help="Optional project filter for cost calculation.",
    )
    py.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    py.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress human-readable output (no effect with --json).",
    )
    py.set_defaults(func=c.cmd_sync_week)

def _build_report_parser(subparsers, name, *, help_text, xref=None, fixed_source=None):
    """Build the `report` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block with
    call-time `c = _cctally()` binding.
    """
    c = _cctally()
    pr = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            (
                """\
                Report Codex quota-window dollars per percent.

                Each native quota window retains its own reset identity; the
                report never invents Claude subscription weeks.
                """
                if fixed_source == "codex" else
                """\
                Report Antigravity quota cycles beside the spend of the same
                time.

                Each pool and window stays separate. Dollars per percent is
                withheld with its reason, because Antigravity spend names no
                account.
                """
                if fixed_source == "antigravity" else
                    """\
                    Report current and historical dollars per 1% weekly usage.

                    For each week, report joins:
                      - latest usage snapshot (%)
                      - latest cost snapshot (USD)
                    then computes USD / percent.
                    """
            )
        ),
        epilog=textwrap.dedent(
            (
                """\
                Examples:
                  cctally codex report
                  cctally codex report --sync-current
                  cctally codex report --weeks 12 --json
                """
                if fixed_source == "codex" else
                """\
                Examples:
                  cctally antigravity report
                  cctally antigravity report --weeks 12 --json
                  cctally antigravity report --format md
                """
                if fixed_source == "antigravity" else
                    """\
                    Examples:
                      cctally report
                      cctally report --sync-current
                      cctally report --weeks 12 --json
                    """
            )
        ),
    )
    pr.add_argument(
        "--weeks",
        type=int,
        default=8,
        help=("How many recent native Codex quota windows to include in the trend."
              if fixed_source == "codex" else
              "How many recent quota cycles to include for each pool and window."
              if fixed_source == "antigravity" else
              "How many recent week windows to include in the trend."),
    )
    if fixed_source == "antigravity":
        _neutral_defaults(pr, sync_current=False, detail=False)
    else:
        pr.add_argument(
            "--sync-current",
            action="store_true",
            help=("Sync Codex accounting and reconcile native quota state first, then "
                  "generate the report." if fixed_source == "codex" else
                  "Run sync-week first, then generate the report."),
        )
    if fixed_source in ("codex", "antigravity"):
        _neutral_defaults(pr, week_start_name=None, mode="auto", offline=False,
                          project=None)
    else:
        pr.add_argument(
            "--week-start-name",
            default=None,
            choices=list(WEEKDAY_MAP.keys()),
            help="Week-start day used if report falls back to date-only week logic.",
        )
        pr.add_argument(
            "--mode",
            default="auto",
            choices=["auto", "calculate", "display"],
            help="Mode passed to sync-week when --sync-current is used.",
        )
        pr.add_argument(
            "--offline",
            action="store_true",
            help="Pass --offline to sync-week when --sync-current is used.",
        )
        pr.add_argument(
            "--project",
            default=None,
            help="Project filter passed to sync-week when --sync-current is used.",
        )
    pr.add_argument(
        "--reveal-projects",
        action="store_true",
        dest="reveal_projects",
        help="In --format output, show real project basenames instead of "
             "the default project-1, project-2, ... anonymization.",
    )
    if fixed_source != "antigravity":
        pr.add_argument(
            "--detail",
            action="store_true",
            help=("Include native quota-window attribution detail."
                  if fixed_source == "codex" else
                  "Include per-percent cost milestones for the current week."),
        )
    _add_tz_arg(pr, utc_default=fixed_source == "antigravity")
    _add_no_color_arg(pr)
    _add_source_args(pr, sources=REPORT_SOURCES, fixed_source=fixed_source,
                     speed=True)
    _add_share_args(pr)
    _add_analytics_account_arg(pr, fixed_source=fixed_source,
                               accounts=(None, "claude", "antigravity"))
    pr.set_defaults(func=c.cmd_report)
    return pr

def _build_forecast_parser(subparsers, name, *, help_text, xref=None):
    """Build the `forecast` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block with
    call-time `c = _cctally()` binding.
    """
    c = _cctally()
    fc = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=_with_xref(textwrap.dedent(
                    """\
                    Forecast end-of-week usage % and daily $ / % budgets to stay under
                    target ceilings (default 100% and 90%). Reads current-week
                    `weekly_usage_snapshots` + `session_entries`; never writes.
                    """
                ), xref),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally forecast
                      cctally forecast --json
                      cctally forecast --status-line --no-sync
                      cctally forecast --targets 100,95,85

                    Status-line integration (add to ~/.claude/statusline-command.sh):
                      forecast_seg=$(cctally forecast --status-line --no-sync 2>/dev/null)
                      # ...then include "$forecast_seg" in your prompt composition.
                    """
                ),
    )
    fc.add_argument("--reveal-projects", action="store_true", dest="reveal_projects",
                    help="In --format output, show real project basenames instead of "
                         "the default project-1, project-2, ... anonymization.")
    fc.add_argument("--tz", default=None, type=_argparse_tz, metavar="TZ",
                    help="Display timezone: local, utc, or IANA name. "
                         "Overrides config display.tz for this call.")
    fc.add_argument("--targets", default="100,90",
                    help="Comma-separated integer ceilings (default: 100,90).")
    fc.add_argument("--explain", action="store_true",
                    help="Append rationale footer with rate values and source captions.")
    fc.add_argument("--no-sync", action="store_true", dest="no_sync",
                    help="Skip sync_cache(); recommended for status-line use.")
    fc.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                    help="Color output control (also honors NO_COLOR).")
    # The forecast resolves its color itself, so this is the spelling of
    # `--color never` that every provider leaf has; the last of the two wins.
    fc.add_argument("--no-color", action="store_const", const="never",
                    dest="color", default=argparse.SUPPRESS,
                    help="Same as --color never.")
    fc.add_argument("--as-of", dest="as_of", default=None, help=argparse.SUPPRESS)
    _add_share_args(fc, has_status_line=True)
    _add_account_arg(fc)
    fc.set_defaults(func=c.cmd_forecast)
    return fc

def _build_budget_parser(subparsers, name, *, help_text, xref=None):
    """Build the `budget` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    bg = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Track spend against a budget per provider. --vendor (or
                    --source) selects Claude (default), Codex or Antigravity
                    for set/unset, and Antigravity for status (Codex status
                    appears alongside Claude in bare `cctally budget`). A
                    Claude budget covers the subscription week or a calendar
                    period, the others a calendar period. Shows spend, pace,
                    the projected end of the period, and a verdict (ok / warn /
                    over). `budget set <amount>` and `budget unset` manage the
                    budget; for spend alerts see `cctally alerts`.
                    """
                ),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally budget
                      cctally budget set 300
                      cctally budget unset
                      cctally budget set 25 --project
                      cctally budget --json
                      cctally budget --format md
                    """
                ),
    )
    bg.add_argument("action", nargs="?", choices=["set", "unset"], default=None,
                    help="`set <amount>` to set the weekly budget, `unset` to clear it.")
    bg.add_argument("amount", nargs="?", default=None,
                    help="Target USD for `budget set` (e.g. 300).")
    bg.add_argument("--config", default=None,
                    help="Read status from this config file (read-only; "
                         "rejected on set/unset).")
    bg.add_argument(
        "--project", nargs="?", const="__CWD__", default=None,
        help="Set/unset a per-project budget for this git repo "
             "(bare = current directory's git-root; or pass a path).")
    bg.add_argument(
        "--vendor", "--source", dest="vendor",
        choices=["claude", "codex", "antigravity"], default="claude",
        help="Which provider budget set/unset operate on (default claude), or "
             "'antigravity' for Antigravity status. --source is an alias of "
             "--vendor (Codex status renders alongside Claude in bare "
             "`cctally budget`). Codex and Antigravity budgets are "
             "calendar-period only; an Antigravity budget is vendor-wide.")
    bg.add_argument(
        "--period",
        # Accept both canonical and short spellings; the command handler
        # normalizes short->canonical and rejects `--vendor codex
        # --period subscription-week` (Codex has no Anthropic week). The choices
        # are single-sourced from `_BUDGET_PERIOD_CHOICES` (derived from the same
        # short→canonical map the normalizer uses), so they can't drift from the
        # handler (code-review #5).
        choices=c._BUDGET_PERIOD_CHOICES,
        default=None,
        help="Budget period: subscription-week (claude only) / calendar-week "
             "/ calendar-month. Default: preserve the stored period, else the "
             "per-vendor default (claude=subscription-week, codex and "
             "antigravity=calendar-month).")
    bg.add_argument("--reveal-projects", action="store_true", dest="reveal_projects",
                    help="Show real project basenames in the per-project section "
                         "of --format output (default anonymizes to project-1/…).")
    bg.add_argument("--tz", default=None, type=_argparse_tz, metavar="TZ",
                    help="Display timezone: local, utc, or IANA name. "
                         "Overrides config display.tz for this call.")
    _add_share_args(bg)
    bg.set_defaults(func=c.cmd_budget)

def _build_percent_breakdown_parser(subparsers, name, *, help_text, xref=None):
    """Build the `percent-breakdown` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    pb = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=_with_xref(textwrap.dedent(
                    """\
                    Show the cumulative and marginal cost at each integer percent threshold
                    for a given week. Milestones are recorded automatically when
                    record-usage stores a snapshot crossing a new integer percent.
                    """
                ), xref),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally percent-breakdown
                      cctally percent-breakdown --week-start 2026-03-20
                      cctally percent-breakdown --json
                    """
                ),
    )
    pb.add_argument(
        "--week-start",
        default=None,
        metavar="YYYY-MM-DD",
        help="Week start date. Defaults to the current week.",
    )
    pb.add_argument(
        "--week-start-name",
        default=None,
        choices=list(WEEKDAY_MAP.keys()),
        help="Week-start day used when no explicit date or usage data is available.",
    )
    pb.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    pb.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    _add_no_color_arg(pb)
    _add_account_arg(pb)
    pb.set_defaults(func=c.cmd_percent_breakdown)
    return pb

def _build_five_hour_breakdown_parser(subparsers, name, *, help_text, xref=None):
    """Build the `five-hour-breakdown` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    fhbd = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=_with_xref(textwrap.dedent(
                    """\
                    Show cumulative + marginal cost at each integer percent threshold
                    inside one 5h block. Mirrors percent-breakdown for the 5h axis.
                    """
                ), xref),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally five-hour-breakdown
                      cctally five-hour-breakdown --block-start 2026-04-30T19:30
                      cctally five-hour-breakdown --ago 1
                      cctally five-hour-breakdown --json
                    """
                ),
    )
    fhbd.add_argument(
        "--block-start",
        default=None,
        metavar="ISO8601",
        dest="block_start",
        help="Block start (e.g. 2026-04-30T19:30, naive=UTC).",
    )
    fhbd.add_argument(
        "--ago",
        default=None,
        type=int,
        metavar="N",
        help="Relative selector: 0=current, 1=previous, etc.",
    )
    fhbd.add_argument(
        "--json",
        action="store_true",
        help="Emit camelCase JSON (schemaVersion 1).",
    )
    _add_no_color_arg(fhbd)
    fhbd.add_argument(
        "--tz",
        default=None,
        type=_argparse_tz,
        metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    _add_account_arg(fhbd)
    fhbd.set_defaults(func=c.cmd_five_hour_breakdown)
    return fhbd

def _build_tui_parser(subparsers, name, *, help_text, xref=None):
    """Build the `tui` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    tp = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Live terminal dashboard with four refreshing panels:
                      - Current week % and 5-hour window
                      - Forecast verdict + projections + daily $ budgets
                      - $/1% trend over the last 8 weeks (with sparkline)
                      - Recent Claude sessions (last 100, scrollable)

                    Two visual variants — conventional 2x2 grid and expressive
                    hero layout — toggleable at runtime with `v`.

                    Requires the `rich` Python package.
                    """
                ),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally tui
                      cctally tui --expressive
                      cctally tui --refresh 2 --sync-interval 30
                      cctally tui --no-sync
                    """
                ),
    )
    tp.add_argument(
        "--variant",
        choices=("conventional", "expressive"),
        default="conventional",
        help="Initial layout variant (press 'v' at runtime to toggle).",
    )
    tp.add_argument(
        "--expressive",
        action="store_const",
        dest="variant",
        const="expressive",
        help="Shortcut for --variant expressive.",
    )
    tp.add_argument(
        "--refresh",
        type=c._tui_refresh_interval_type,
        default=1.0,
        metavar="SECONDS",
        help="UI redraw cadence (default: 1.0).",
    )
    tp.add_argument(
        "--sync-interval",
        type=c._tui_sync_interval_type,
        default=10.0,
        metavar="SECONDS",
        dest="sync_interval",
        help="Background JSONL sync cadence (default: 10).",
    )
    tp.add_argument(
        "--no-sync",
        action="store_true",
        dest="no_sync",
        help="Disable background sync; render from cache only.",
    )
    tp.add_argument(
        "--no-color",
        action="store_true",
        dest="no_color",
        help="Disable ANSI color (NO_COLOR env var also respected).",
    )
    tp.add_argument(
        "--tz",
        default=None,
        type=_argparse_tz,
        metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    tp.add_argument("--as-of", dest="as_of", default=None, help=argparse.SUPPRESS)
    tp.add_argument(
        "--snapshot-module", dest="snapshot_module", default=None, help=argparse.SUPPRESS
    )
    tp.add_argument(
        "--render-once", action="store_true", dest="render_once", help=argparse.SUPPRESS
    )
    tp.add_argument(
        "--force-size", dest="force_size", default=None, metavar="WxH",
        help=argparse.SUPPRESS
    )
    tp.set_defaults(func=c.cmd_tui)

def _build_dashboard_parser(subparsers, name, *, help_text, xref=None):
    """Build the `dashboard` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    dp = subparsers.add_parser(
        name,
        help=help_text,
        description="Start a local web server rendering a live dashboard of your "
                    "subscription usage, weekly cost trend, and recent sessions. "
                    "Press Ctrl-C to stop. Two variants are served by the companion "
                    "'tui' subcommand for terminal-only use.",
    )
    dp.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port to bind (default: 8789; 8790 under the preview channel).",
    )
    dp.add_argument(
        "--host",
        default=None,
        help=("Bind host (default: from config dashboard.bind, fallback "
              "127.0.0.1 — loopback-only). Use --host 0.0.0.0 to opt in "
              "to LAN exposure (no auth on /api/* — trusted networks only)."),
    )
    dp.add_argument(
        "--no-browser",
        action="store_true",
        help="Skip auto-opening the browser to the dashboard URL.",
    )
    dp.add_argument(
        "--sync-interval",
        type=c._tui_sync_interval_type,  # reuse the TUI validator
        default=5.0,
        dest="sync_interval",
        help="Background snapshot-rebuild cadence in seconds (default: 5).",
    )
    dp.add_argument(
        "--no-sync",
        action="store_true",
        dest="no_sync",
        help="Freeze the snapshot at startup; skip background rebuilds.",
    )
    dp.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    dp.set_defaults(func=c.cmd_dashboard)

def _build_record_usage_parser(subparsers, name, *, help_text, xref=None):
    """Build the `record-usage` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    ru = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Record usage percentage from Claude Code status line rate_limits data.
                    Called automatically by the status line script after each assistant message.
                    """
                ),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally record-usage --percent 14.2 --resets-at 1744531200
                      cctally record-usage --percent 14.2 --resets-at 1744531200 \\
                        --five-hour-percent 38.5 --five-hour-resets-at 1744502400

                    Status line integration (add to ~/.claude/statusline-command.sh):
                      if [ -n "$week_pct" ] && [ -n "$week_resets" ]; then
                          record_args="--percent $week_pct --resets-at ${week_resets%.*}"
                          if [ -n "$five_pct" ] && [ -n "$five_resets" ]; then
                              record_args="$record_args --five-hour-percent $five_pct --five-hour-resets-at ${five_resets%.*}"
                          fi
                          cctally record-usage $record_args &
                      fi

                    Note: this direct recipe cannot tell an idle session's cached
                    reading from a fresh one after a credit, so an idle session can
                    record a value the credit already retired. `cctally statusline`
                    can tell them apart; prefer it as the status line command.
                    """
                ),
    )
    ru.add_argument(
        "--percent",
        required=True,
        type=float,
        help="7-day utilization percentage (0-100).",
    )
    ru.add_argument(
        "--resets-at",
        required=True,
        help="7-day window reset timestamp (Unix epoch seconds).",
    )
    ru.add_argument(
        "--five-hour-percent",
        type=float,
        default=None,
        help="5-hour utilization percentage (0-100).",
    )
    ru.add_argument(
        "--five-hour-resets-at",
        default=None,
        help="5-hour window reset timestamp (Unix epoch seconds).",
    )
    ru.set_defaults(func=c.cmd_record_usage)

def _build_record_credit_parser(subparsers, name, *, help_text, xref=None):
    """Build the `record-credit` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    rc = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=_with_xref(textwrap.dedent(
                    """\
                    Record an in-place weekly (7d) credit that the auto-detector
                    misses (a sub-25pp, non-zero drop — e.g. Anthropic lowered your
                    7d % from 46 to 31 without a clean reset). Writes a
                    weekly_credit_floors clamp row (no week re-anchor — the same week
                    continues), lowers hwm-7d, and inserts a post-credit snapshot so
                    reports and the statusline read the credited value.
                    Preview + confirm by default.
                    """
                ), xref),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      cctally record-credit --to 31              # baseline auto-read from HWM
                      cctally record-credit --to 31 --dry-run    # preview, write nothing
                      cctally record-credit --to 31 --yes        # apply without prompting

                    Exit codes: 0 success (incl. --dry-run and an interactive decline),
                    2 validation/refuse, 3 on a database error.
                    """
                ),
    )
    rc.add_argument("--to", required=True, type=float,
                    help="New post-credit weekly %% (0-100).")
    rc.add_argument("--from", dest="from_pct", metavar="FROM", type=float, default=None,
                    help="Pre-credit baseline %% (default: current HWM for the week).")
    rc.add_argument("--at", default=None,
                    help="Effective credit moment (ISO; naive=UTC; default now).")
    rc.add_argument("--week", default=None,
                    help="week_start_date YYYY-MM-DD (default: current week).")
    rc.add_argument("--dry-run", action="store_true",
                    help="Preview only; write nothing.")
    rc.add_argument("--yes", action="store_true",
                    help="Apply without the confirm prompt.")
    rc.add_argument("--force", action="store_true",
                    help="Re-record when a credit is already fully recorded for the week.")
    rc.add_argument("--json", action="store_true",
                    help="Machine output (schemaVersion 1).")
    _add_no_color_arg(rc)
    rc.set_defaults(func=c.cmd_record_credit)
    return rc

def _build_refresh_usage_parser(subparsers, name, *, help_text, xref=None):
    """Build the `refresh-usage` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    rfu = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Force a fresh fetch of seven_day.utilization and five_hour.utilization
                    from Anthropic's OAuth usage API, persist it via the same path
                    record-usage uses (HWM, percent_milestones, weekly_usage_snapshots),
                    and bust the statusline OAuth cache file at
                    /tmp/claude-statusline-usage-cache.json so the next status-line tick
                    also gets fresh data.

                    Use this when the displayed 7d percent is stale (e.g., you've
                    been away from Claude Code and the status-line hasn't fired
                    recently). Otherwise the status-line script handles refresh
                    automatically every minute.
                    """
                ),
        epilog=textwrap.dedent(
                    """\
                    Examples:
                      ccusage-refresh-usage                  # one-liner output
                      ccusage-refresh-usage --json | jq .    # scriptable
                      ccusage-refresh-usage --quiet          # silent (exit code only)

                    Exit codes: 0 success / 2 no OAuth token / 3 network failure
                    / 4 malformed API response / 5 record-usage internal failure.
                    """
                ),
    )
    rfu.add_argument("--json", action="store_true",
                     help="Emit schema_version=1 JSON to stdout instead of one-liner.")
    rfu.add_argument("--quiet", action="store_true",
                     help="Suppress stdout; exit code is the only success signal.")
    rfu.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                     help="Color output control (also honors NO_COLOR).")
    rfu.add_argument("--timeout", type=float, default=5.0,
                     help="HTTP timeout in seconds (default: 5.0).")
    rfu.set_defaults(func=c.cmd_refresh_usage)

def _build_cache_report_parser(subparsers, name, *, help_text, xref=None, fixed_source=None):
    """Build the `cache-report` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    cache_description = {
        None: "Report Claude cache diagnostics, Codex cached-input/token reuse, "
              "or Antigravity cache-read share and savings.",
        "claude": "Report Claude cache diagnostics.",
        "codex": "Report Codex cached-input/token reuse.",
        "antigravity": "Report Antigravity cache-read share and savings.",
    }[fixed_source]
    # The fixed Codex and Antigravity leaves have no Claude diagnostics (#1278).
    claude_options = fixed_source in (None, "claude")
    command, sort_example = {
        "codex": ("cctally codex cache-report", "reuse"),
        "antigravity": ("cctally antigravity cache-report", "cost"),
    }.get(fixed_source, ("cctally cache-report", "cache"))
    pc = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=cache_description,
        epilog=textwrap.dedent(
                    f"""\
                    Examples:
                      {command}
                      {command} --days 14
                      {command} --since 2026-04-10 --until 2026-04-18
                      {command} --by-session --days 14
                      {command} --by-session --sort {sort_example}
                      {command} --json
                    """
                ),
    )
    pc.add_argument(
        "--days",
        type=int,
        default=7,
        help="Number of recent days to include.",
    )
    pc.add_argument(
        "--since",
        default=None,
        help="Lower window bound (ISO 8601, e.g., '2026-04-10' or "
             "'2026-04-10T10:00:00Z'). If omitted, falls back to --days.",
    )
    pc.add_argument(
        "--until",
        default=None,
        help="Upper window bound (ISO 8601). If omitted, defaults to now.",
    )
    pc.add_argument(
        "--by-session",
        action="store_true",
        dest="by_session",
        help="Group by source-native session identity instead of by date. "
             "Adds identity, Last Activity, and Project columns.",
    )
    pc.add_argument(
        "-O", "--offline",
        action=argparse.BooleanOptionalAction, default=False,
        help="Use cached pricing data in ccusage. Session A (spec §7.1.2)"
             " promotes the existing flag to BooleanOptionalAction + -O"
             " short form so the ccusage drop-in alias surface (-O,"
             " --offline, --no-offline) all work on cache-report; the"
             " behavior under each is unchanged (cctally is always"
             " offline — args.offline still lands as a bool).",
    )
    pc.add_argument(
        "--project",
        default=None,
        help="Filter to a specific project.",
    )
    if claude_options:
        pc.add_argument(
            "--anomaly-threshold-pp",
            type=int,
            default=15,
            dest="anomaly_threshold_pp",
            help="Claude cache %% drop threshold (percentage points) vs. a trailing "
                 "median. Default: 15. This flag does NOT read config.json:"
                 " cache_report.anomaly_threshold_pp, which the dashboard writes"
                 " and the dashboard and TUI read.",
        )
        pc.add_argument(
            "--anomaly-window-days",
            type=int,
            default=14,
            dest="anomaly_window_days",
            help="Trailing window (days) for baseline median computation. "
                 "Default: 14.",
        )
        pc.add_argument(
            "--no-anomaly",
            action="store_true",
            dest="no_anomaly",
            help="Disable Claude cache anomaly triggers.",
        )
    else:
        _neutral_defaults(pc, anomaly_threshold_pp=15, anomaly_window_days=14,
                          no_anomaly=False)
    pc.add_argument(
        "--sort",
        choices={
            None: ["date", "net", "cache", "recent", "cost", "anomaly", "reuse"],
            "claude": ["date", "net", "cache", "recent", "cost", "anomaly"],
            "codex": ["date", "recent", "cost", "reuse"],
            "antigravity": ["date", "recent", "cost"],
        }[fixed_source],
        default=None,
        dest="sort",
        help=("Override sort order; valid values depend on the selected source."
              if fixed_source is None else "Override sort order."),
    )
    pc.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    pc.add_argument(
        "--reveal-projects", action="store_true", dest="reveal_projects",
        help="In --format output, show real project basenames instead of "
             "the default project-1, project-2, ... anonymization.",
    )
    _add_ccusage_alias_args(pc, ansi_emit=False)
    _add_source_args(pc, sources=ANALYTICS_SOURCES,
                     fixed_source=fixed_source, speed=True)
    _add_share_args(pc)
    _add_analytics_account_arg(pc, fixed_source=fixed_source,
                               accounts=(None, "claude"))
    pc.set_defaults(func=c.cmd_cache_report)
    return pc

def _build_range_cost_parser(subparsers, name, *, help_text, xref=None, fixed_source=None):
    """Build the `range-cost` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    range_description = {
        None: "Compute USD cost for an absolute time range from Claude, Codex, "
              "Antigravity, or all three.",
        "claude": "Compute USD cost for a Claude absolute time range.",
        "codex": "Compute USD cost for a Codex absolute time range.",
        "antigravity": "Compute USD cost for an Antigravity absolute time range.",
    }[fixed_source]
    command = ("cctally range-cost" if fixed_source in (None, "claude")
               else f"cctally {fixed_source} range-cost")
    examples = ['"2026-04-10T10:00:00+03:00"',
                '"2026-04-10T10:00:00Z" -e "2026-04-12T10:00:00Z" --breakdown',
                '"2026-04-10T10:00:00Z" --json']
    if fixed_source != "antigravity":
        examples.append('"2026-04-10T10:00:00Z" --total-only')
    rc = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=range_description,
        epilog="Examples:\n" + "".join(
            f"  {command} -s {example}\n" for example in examples),
    )
    rc.add_argument(
        "-s", "--start",
        required=True,
        help="Start timestamp (ISO 8601)",
    )
    rc.add_argument(
        "-e", "--end",
        default=None,
        help="End timestamp (ISO 8601, default: now)",
    )
    if fixed_source in (None, "claude"):
        rc.add_argument(
            "-m", "--mode",
            default="auto",
            choices=["auto", "calculate", "display"],
            help="Cost calculation mode.",
        )
    else:
        _neutral_defaults(rc, mode="auto")
    rc.add_argument(
        "-p", "--project",
        default=None,
        help="Filter to a specific project.",
    )
    rc.add_argument(
        "-b", "--breakdown",
        action="store_true",
        help="Show per-model usage and cost breakdown.",
    )
    if fixed_source == "antigravity":
        _neutral_defaults(rc, total_only=False)
    else:
        rc.add_argument(
            "--total-only",
            action="store_true",
            dest="total_only",
            help="Print numeric USD total only.",
        )
    rc.add_argument(
        "--reveal-projects", action="store_true", dest="reveal_projects",
        help="In --format output, show real project basenames instead of "
             "the default project-1, project-2, ... anonymization.",
    )
    rc.add_argument(
        "-z", "--timezone", default=None, metavar="TZ",
        help="Accepted for ccusage drop-in compat; no effect here, because "
             "range-cost prints no time. A bound without an offset is read in "
             "this computer's zone.",
    )
    _add_ccusage_alias_args(rc, ansi_emit=False)
    _add_source_args(rc, sources=ANALYTICS_SOURCES,
                     fixed_source=fixed_source, speed=True)
    _add_share_args(rc)
    _add_analytics_account_arg(rc, fixed_source=fixed_source,
                               accounts=(None, "claude"))
    rc.set_defaults(func=c.cmd_range_cost)
    return rc

def _build_five_hour_blocks_parser(subparsers, name, *, help_text, xref=None):
    """Build the `five-hour-blocks` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    fhb = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=_with_xref(
            "Show usage grouped by API-anchored 5-hour blocks (analytics view, "
            "distinct from `cctally blocks` upstream-parity drop-in).", xref),
        epilog=textwrap.dedent("""\
                    Examples:
                      cctally five-hour-blocks
                      cctally five-hour-blocks --since 20260420
                      cctally five-hour-blocks --breakdown model
                      cctally five-hour-blocks --breakdown project --json
                """),
    )
    _add_since_until_args(
        fhb, metavar_since="YYYYMMDD", metavar_until="YYYYMMDD",
        help_since="Filter from date (inclusive).",
        help_until="Filter until date (inclusive).")
    fhb.add_argument(
        "--breakdown",
        choices=("model", "project"),
        default=None,
        help="Add per-axis rollup-child rows under each block.",
    )
    fhb.add_argument(
        "--reveal-projects",
        action="store_true",
        dest="reveal_projects",
        help="In --format output, show real project basenames instead of "
             "the default project-1, project-2, ... anonymization.",
    )
    _add_no_color_arg(fhb)
    fhb.add_argument(
        "--tz",
        default=None,
        type=_argparse_tz,
        metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.",
    )
    _add_ccusage_alias_args(fhb, ansi_emit=False)
    _add_mode_arg(fhb, noop=True)
    _add_share_args(fhb)
    _add_account_arg(fhb)
    fhb.set_defaults(func=c.cmd_five_hour_blocks)
    return fhb

def _build_cache_sync_parser(subparsers, name, *, help_text, xref=None):
    """Build the `cache-sync` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    p_cache_sync = subparsers.add_parser(
        name,
        help=help_text,
    )
    p_cache_sync.add_argument(
        "--rebuild",
        action="store_true",
        help="Read every transcript again from its start; the costs of "
             "missing ones stay",
    )
    p_cache_sync.add_argument(
        "--source",
        choices=CACHE_SYNC_SOURCES,
        default="all",
        help="Which ingest half to sync/rebuild (default: all).",
    )
    p_cache_sync.add_argument(
        "--prune-orphans",
        action="store_true",
        help="Remove the costs of Claude transcripts that are gone from disk "
             "(e.g. a deleted git worktree). Nothing else removes them.",
    )
    p_cache_sync.add_argument(
        "--prune-conversations",
        action="store_true",
        help="Take conversations older than conversation.retention_days "
             "(default 90) out of the viewer and the search index now. Your "
             "transcript files are not touched.",
    )
    p_cache_sync.set_defaults(func=c.cmd_cache_sync)

def _build_project_parser(subparsers, name, *, help_text, xref=None, fixed_source=None):
    """Build the `project` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    project_description = {
        None: (
            "Aggregate project usage. Claude uses subscription weeks; Codex and "
            "Antigravity use calendar weeks; --source all uses an absolute "
            "calendar range."
        ),
        "claude": "Aggregate Claude project usage for subscription weeks.",
        "codex": "Aggregate Codex project usage for calendar weeks.",
        "antigravity": "Aggregate Antigravity project usage for calendar weeks.",
    }[fixed_source]
    p_project = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=project_description,
        epilog=textwrap.dedent(("""\
                    Examples:
                      cctally codex project
                      cctally codex project --weeks 4
                      cctally codex project --project project:0123456789abcdef01234567
                      cctally codex project --breakdown --sort cost --order desc
                      cctally codex project --group full-path --json
                """ if fixed_source == "codex" else """\
                    Examples:
                      cctally antigravity project
                      cctally antigravity project --weeks 4
                      cctally antigravity project --project project:0123456789abcdef01234567
                      cctally antigravity project --breakdown --sort cost --order desc
                      cctally antigravity project --group full-path --json
                """ if fixed_source == "antigravity" else """\
                    Examples:
                      cctally project
                      cctally project --weeks 4
                      cctally project --since 20260401 --until 20260414
                      cctally project --project ccusage --model sonnet
                      cctally project --breakdown --sort used --order desc
                      cctally project --group full-path --json
                """)),
    )
    _add_since_until_args(
        p_project, metavar_since="YYYYMMDD", metavar_until="YYYYMMDD",
        help_since="Inclusive start date (YYYY-MM-DD or YYYYMMDD).",
        help_until="Inclusive end date (YYYY-MM-DD or YYYYMMDD).")
    p_project.add_argument("--weeks", type=int, default=None,
                           help=("Last N Codex calendar weeks ending now."
                                 if fixed_source == "codex" else
                                 "Last N Antigravity calendar weeks ending now."
                                 if fixed_source == "antigravity" else
                                 "Last N subscription weeks ending now."
                                 if fixed_source == "claude" else
                                 "Last N weeks ending now: Claude subscription, Codex and "
                                 "Antigravity calendar; all uses an absolute calendar range."))
    p_project.add_argument("--project", action="append", default=[], metavar="PATTERN",
                           help=("Filter by an exact opaque project key or collision-safe display "
                                 "label (repeatable, OR)."
                                 if fixed_source in ("codex", "antigravity") else
                                 "Substring filter on project display key (repeatable, OR)."))
    p_project.add_argument("--model", action="append", default=[], metavar="PATTERN",
                           help="Substring filter on model name (repeatable, OR).")
    p_project.add_argument("-b", "--breakdown", action="store_true",
                           help="Add per-model child rows under each project.")
    p_project.add_argument("-o", "--order", choices=("asc", "desc"), default="desc",
                           help="Sort direction (default: desc).")
    p_project.add_argument("--sort", choices=(("cost", "name", "last-seen")
                                                if fixed_source in ("codex", "antigravity")
                                                else ("cost", "used", "name", "last-seen")),
                           default="cost",
                           help=("Sort key (default: cost; Claude-only used-percent ordering is "
                                 "unavailable)."
                                 if fixed_source in ("codex", "antigravity") else
                                 "Sort key (default: cost)."))
    p_project.add_argument("--group", choices=("git-root", "full-path"), default="git-root",
                           help="Bucket by resolved git-root (default) or raw project_path.")
    p_project.add_argument("--reveal-projects", action="store_true", dest="reveal_projects",
                           help="In --format output, show real project basenames instead of "
                                "the default project-1, project-2, ... anonymization.")
    p_project.add_argument("--no-color", action="store_true", dest="no_color",
                           help="Disable ANSI color.")
    p_project.add_argument("--tz", default=None, type=_argparse_tz, metavar="TZ",
                           help="Display timezone: local, utc, or IANA name. "
                                "Overrides config display.tz for this call.")
    _add_ccusage_alias_args(p_project, ansi_emit=True)
    _add_source_args(p_project, sources=ANALYTICS_SOURCES,
                     fixed_source=fixed_source, speed=True)
    _add_share_args(p_project)
    _add_analytics_account_arg(p_project, fixed_source=fixed_source,
                               accounts=(None, "claude"))
    p_project.set_defaults(func=c.cmd_project)
    return p_project

def _build_diff_parser(subparsers, name, *, help_text, xref=None, fixed_source=None):
    """Build the `diff` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    diff_p = subparsers.add_parser(
        name,
        help=help_text,
    )
    diff_p.add_argument("--a", required=True,
        help="Window A token (this-week | last-week | Nw-ago | this-month | last-month | Nm-ago | last-Nd | prev-Nd | YYYY-MM-DD..YYYY-MM-DD)")
    diff_p.add_argument("--b", required=True, help="Window B token (same grammar as --a)")
    diff_p.add_argument("--allow-mismatch", action="store_true",
        help="Permit mismatched window lengths (deltas normalized per-day)")
    diff_p.add_argument(
        "--only",
        help=("Comma-separated section list: overall,models,projects,cache"
              if fixed_source in ("claude", "antigravity") else
              "Comma-separated section list: overall,models,projects,token-reuse"
              if fixed_source == "codex" else
              "Comma-separated section list: overall,models,projects; "
              "cache (Claude and Antigravity); token-reuse (Codex only)"),
    )
    diff_p.add_argument("--with", dest="with_extra",
        help="Comma-separated opt-in sections (trend,time)")
    diff_p.add_argument("--all", dest="show_all", action="store_true",
        help="Show all rows (bypass noise filter)")
    diff_p.add_argument("--min-delta", type=float, dest="min_delta_usd",
        help="Override |Δ$| noise threshold (default 0.10)")
    diff_p.add_argument("--min-delta-pct", type=float,
        help="Override |Δ%%| noise threshold (default 1.0)")
    diff_p.add_argument("--sort",
        choices=["delta", "cost-a", "cost-b", "name", "status"], default="delta")
    diff_p.add_argument("--top", type=int, help="Cap rows per section after filter+sort")
    diff_p.add_argument("--sync", action="store_true",
        help="Refresh the selected providers' cached usage data before computing")
    diff_p.add_argument("--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. "
             "Overrides config display.tz for this call.")
    diff_p.add_argument("--no-color", action="store_true")
    diff_p.add_argument("--width", type=int, help=argparse.SUPPRESS)
    diff_p.add_argument("--debug-now", action="store_true", help=argparse.SUPPRESS)
    diff_p.add_argument(
        "--reveal-projects", action="store_true", dest="reveal_projects",
        help="In --format output, show real project basenames instead of "
             "the default project-1, project-2, ... anonymization.",
    )
    _add_ccusage_alias_args(diff_p, ansi_emit=True)
    _add_source_args(diff_p, sources=ANALYTICS_SOURCES,
                     fixed_source=fixed_source, speed=True)
    _add_share_args(diff_p, json_dest="emit_json")
    _add_analytics_account_arg(diff_p, fixed_source=fixed_source,
                               accounts=(None, "claude"))
    diff_p.set_defaults(func=c.cmd_diff)
    return diff_p

def _build_explain_parser(subparsers, name, *, help_text, xref=None, fixed_source=None):
    """Build the `explain` parser (registered via _REGISTRATION; #620 S2).

    `explain` deliberately does NOT adopt the shareable-output surface
    (`--format`/`--theme`/`--output`/`--copy`/`--open`). That surface is a
    separate concern with its own render kernel and byte-stability gates;
    only `--reveal-projects` is shared, because privacy is part of what the
    diagnosis publishes rather than part of how it is shared.
    """
    c = _cctally()
    explain_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=_with_xref(textwrap.dedent(
            """\
            Explain where locally retained usage went, over seven
            contributor classes. Four are accounting-native: expensive model
            mix, one project dominating, one session dominating, and
            concentrated 5-hour bursts. Three are conversation-derived:
            prompt-cache churn, short conversations carrying large context,
            and subagent fan-out.

            Each class reports a contributor when its top subject reaches the
            classification floor of its named denominator, reports no
            contributor when it is measured and nothing reaches the floor,
            and withholds with a typed cause when it cannot be measured. The
            classes overlap, so shares do not sum to 100 percent. Each class
            states the rule in force, so a verdict can be reproduced rather
            than inferred.

            The three conversation-derived classes read the local transcript
            store, so they are withheld where it is absent or unreadable.
            Codex subagent attribution is derived from accounting metadata
            and needs no transcript access.

            Exit codes: 0 for a valid report, including a healthy one and one
            whose fields are withheld; 2 for selector and usage errors; 3 for
            a report-establishment failure.
            """
        ), xref),
    )
    explain_p.add_argument(
        # Defaulted to None rather than to the token itself, so the mutual
        # exclusion below can tell "the user asked for a window" from "nobody
        # said". `cmd_explain` resolves the absent case to `this-week`, which
        # is what keeps the default behaviour and the --help text unchanged.
        "--window", default=None,
        help="Window token (this-week | last-week | Nw-ago | this-month | "
             "last-month | Nm-ago | last-Nd | prev-Nd | "
             "YYYY-MM-DD..YYYY-MM-DD). Default: this-week.",
    )
    # Exact instants, because date grammar cannot express the window a warning
    # fired against: a five-hour block starts at an instant, not on a calendar
    # day. This is the pair the dashboard route already accepts, and the pair
    # every conversation-derived next step carries, so following one reproduces
    # the population the row measured rather than a day that contains it.
    explain_p.add_argument(
        "--start-at", default=None, metavar="ISO",
        help="Exact window start instant, inclusive (ISO 8601, e.g. "
             "2026-08-10T00:00:00Z). Requires --end-at and cannot be "
             "combined with --window.",
    )
    explain_p.add_argument(
        "--end-at", default=None, metavar="ISO",
        help="Exact window end instant, EXCLUSIVE (ISO 8601). Requires "
             "--start-at and cannot be combined with --window.",
    )
    explain_p.add_argument("--json", dest="emit_json", action="store_true",
        help="Emit the stamped JSON envelope instead of the terminal report.")
    explain_p.add_argument(
        "--reveal-projects", action="store_true", dest="reveal_projects",
        help="Show derived project display labels instead of the default "
             "project-1, project-2, ... anonymization. Never shows "
             "filesystem paths, and never widens session identities.",
    )
    _add_tz_arg(explain_p)
    _add_no_color_arg(explain_p)
    _add_source_args(explain_p, sources=ANALYTICS_SOURCES,
                     fixed_source=fixed_source, speed=True)
    _add_analytics_account_arg(explain_p, fixed_source=fixed_source,
                               accounts=(None, "claude", "codex"))
    explain_p.set_defaults(func=c.cmd_explain)
    return explain_p

def _build_claude_parser(subparsers, name, *, help_text, xref=None):
    """Build the `claude` parser (registered via _REGISTRATION; #279 S6 W3).

    Build-once, register-twice: reuses the same leaf builders as the flat
    forms. The nested subparsers deliberately reuse dest="command" so
    args.command resolves to the LEAF name (e.g. "blocks"), which for these
    leaves is the flat name too. A leaf whose flat command has another name
    takes it from `CLAUDE_FLAT_COMMANDS`, so everything that keys on
    args.command, and `_recompute_banner_should_emit` (_cctally_db.py), which
    reads the raw arguments through `resolve_flat_command`, treats both forms
    alike. The leaves, their order and their flags follow the template that
    tests/test_subgroup_routing.py holds the three groups to (#1278).
    """
    claude_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Claude-source usage reports. daily/monthly/weekly/session/blocks are "
                            "drop-ins for `ccusage claude <cmd>`. Each command shares its "
                            "engine with a top-level `cctally` command.",
    )
    claude_sub = claude_p.add_subparsers(dest="command", required=True, metavar="<command>")

    def alias(subparsers, path, builder, *, help_text, note=""):
        flat = CLAUDE_FLAT_COMMANDS[path]
        leaf = builder(subparsers, path[-1], help_text=help_text,
                       xref=f"Same command as `cctally {flat}`.{note}")
        leaf.set_defaults(command=flat)

    _build_daily_parser(claude_sub, "daily",
        help_text="Show usage grouped by date",
        xref="Drop-in for `ccusage claude daily`. Same engine as `cctally daily`.")
    _build_monthly_parser(claude_sub, "monthly",
        help_text="Show usage grouped by month",
        xref="Drop-in for `ccusage claude monthly`. Same engine as `cctally monthly`.")
    _build_weekly_parser(claude_sub, "weekly",
        help_text="Show usage grouped by subscription week",
        xref="Drop-in for `ccusage claude weekly`. Same engine as `cctally weekly`.")
    _build_session_parser(claude_sub, "session",
        help_text="Show usage grouped by session",
        xref="Drop-in for `ccusage claude session`. Same engine as `cctally session`.")
    _build_project_parser(claude_sub, "project",
        help_text="Roll usage up by project", fixed_source="claude")
    _build_diff_parser(claude_sub, "diff",
        help_text="Compare usage between two windows", fixed_source="claude")
    _build_range_cost_parser(claude_sub, "range-cost",
        help_text="Compute USD cost for a time range", fixed_source="claude")
    _build_cache_report_parser(claude_sub, "cache-report",
        help_text="Show cache analytics", fixed_source="claude")
    _build_report_parser(claude_sub, "report",
        help_text="Show dollars-per-percent report", fixed_source="claude")
    _build_explain_parser(claude_sub, "explain",
        help_text="Explain where locally retained Claude usage went",
        fixed_source="claude")
    alias(claude_sub, ("percent-breakdown",), _build_percent_breakdown_parser,
          help_text="Show per-percent cost milestones for a week")
    quota = claude_sub.add_parser(
        "quota",
        help="Claude quota: forecast, 5-hour blocks, credits and metering rate",
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            """\
            Claude quota: the forecast of the current week, the 5-hour blocks
            and their percent crossings, a weekly credit that cctally did not
            detect, and the metering rate. Each leaf is a top-level command
            under another name.

            `cctally quota`, without a provider, is the metering rate alone.
            Here that is `cctally claude quota rate`.
            """
        ),
    )
    quota_sub = quota.add_subparsers(dest="quota_command", required=True,
                                     metavar="<command>")
    alias(quota_sub, ("quota", "forecast"), _build_forecast_parser,
          help_text="Project current-week usage to reset; show daily budgets")
    alias(quota_sub, ("quota", "blocks"), _build_five_hour_blocks_parser,
          help_text="List API-anchored 5h blocks with rollup totals",
          note=" `cctally claude blocks` is the ccusage drop-in.")
    alias(quota_sub, ("quota", "breakdown"), _build_five_hour_breakdown_parser,
          help_text="Show per-percent milestones inside one 5h block")
    alias(quota_sub, ("quota", "reset"), _build_record_credit_parser,
          help_text="Record an in-place weekly credit that was not detected",
          note=" It shows a preview and asks before it writes.")
    alias(quota_sub, ("quota", "rate"), _build_quota_parser,
          help_text="Report quota consumption and metering-rate changes",
          note=" `cctally claude quota` is the group of every Claude quota view.")
    _build_blocks_parser(claude_sub, "blocks",
        help_text="Show usage grouped by 5-hour session blocks",
        xref="Drop-in for `ccusage claude blocks`. Same engine as `cctally blocks`. "
             "For the API-anchored blocks see `cctally claude quota blocks`.")
    _build_statusline_parser(claude_sub, "statusline",
        help_text="Compact one-line status for Claude Code hooks",
        xref="Canonical `cctally claude statusline` (flat alias: `cctally statusline`). "
             "Drop-in for `ccusage statusline` plus cctally extension segments.")

def _build_codex_parser(subparsers, name, *, help_text, xref=None):
    """Build the `codex` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.

    Same build-once/register-twice + dest="command" leaf-collapse coupling
    as `_build_claude_parser` — see its docstring.
    """
    codex_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Codex-source usage reports. daily/monthly/session are drop-ins for "
                            "`ccusage codex <cmd>`; weekly is a cctally extension. Each shares its "
                            "engine with the matching `cctally codex-<cmd>` alias.",
    )
    codex_sub = codex_p.add_subparsers(dest="command", required=True, metavar="<command>")
    _build_codex_daily_parser(codex_sub, "daily",
        help_text="Show Codex usage grouped by date",
        xref="Drop-in for `ccusage codex daily`. Same engine as `cctally codex-daily`.")
    _build_codex_monthly_parser(codex_sub, "monthly",
        help_text="Show Codex usage grouped by month",
        xref="Drop-in for `ccusage codex monthly`. Same engine as `cctally codex-monthly`.")
    _build_codex_weekly_parser(codex_sub, "weekly",
        help_text="Show Codex usage grouped by 7-day quota week",
        xref="cctally extension (no upstream `ccusage codex weekly`). Same engine as "
             "`cctally codex-weekly`.")
    _build_codex_session_parser(codex_sub, "session",
        help_text="Show Codex usage grouped by session",
        xref="Drop-in for `ccusage codex session`. Same engine as `cctally codex-session`.")
    _build_project_parser(codex_sub, "project",
        help_text="Roll Codex usage up by qualified project", fixed_source="codex")
    _build_diff_parser(codex_sub, "diff",
        help_text="Compare Codex usage between two windows", fixed_source="codex")
    _build_range_cost_parser(codex_sub, "range-cost",
        help_text="Compute Codex USD cost for a time range", fixed_source="codex")
    _build_cache_report_parser(codex_sub, "cache-report",
        help_text="Show Codex token-reuse analytics", fixed_source="codex")
    _build_report_parser(codex_sub, "report",
        help_text="Show Codex quota-window report", fixed_source="codex")
    _build_explain_parser(codex_sub, "explain",
        help_text="Explain where locally retained Codex usage went",
        fixed_source="codex")
    _build_codex_percent_breakdown_parser(codex_sub, "percent-breakdown",
        help_text="Show per-percent cost milestones for one native 7-day cycle")
    _build_codex_quota_parser(codex_sub, "quota",
        help_text="Native root-qualified Codex quota reports")

def _add_antigravity_shared_args(parser: argparse.ArgumentParser) -> None:
    """The Codex leaves' shared flags for an Antigravity leaf (#1144 S1
    §6.10), without `--speed` or the Codex pricing debug report. `--offline`
    is honored here, as `--no-sync`: it skips the inline Antigravity sync."""
    parser.add_argument(
        "-z", "--timezone", default=None, metavar="TZ",
        help="IANA timezone for date bucketing and Date/Last Activity cells.",
    )
    parser.add_argument(
        "-l", "--locale", default=None, metavar="LOCALE",
        help="Accepted for drop-in compat; no-op (dates are not locale-formatted).",
    )
    parser.add_argument(
        "--compact", action="store_true",
        help="Force compact table layout regardless of terminal width.",
    )
    parser.add_argument(
        "--color", action="store_true",
        help="Accepted for drop-in compat; no effect. Color auto-detects from "
             "isatty() and honors NO_COLOR / FORCE_COLOR env; --no-color "
             "turns it off.",
    )
    _add_no_color_arg(parser, camel_case=True)
    parser.add_argument(
        "-O", "--offline", action=argparse.BooleanOptionalAction, default=False,
        help="ccusage's spelling of --no-sync.",
    )
    # Its own option: BooleanOptionalAction reads a `--no-…` name as false
    # before Python 3.14 and refuses it from there.
    parser.add_argument(
        "--no-sync", action="store_true",
        help="Skip the inline Antigravity sync and report what cache.db already "
             "holds. Wins over --no-offline.",
    )
    parser.add_argument(
        "--tz", default=None, type=_argparse_tz, metavar="TZ",
        help="Display timezone: local, utc, or IANA name. Overrides "
             "config display.tz for this call. Takes precedence over "
             "upstream's --timezone for drop-in parity.",
    )


#: The four Antigravity accounting leaves: (name, cmd attribute, help, unit).
#: Mirrors the matching Codex leaf's flags.
_ANTIGRAVITY_LEAVES = (
    ("daily", "cmd_antigravity_daily", "Show Antigravity usage grouped by date",
     "date"),
    ("monthly", "cmd_antigravity_monthly", "Show Antigravity usage grouped by month",
     "month"),
    ("weekly", "cmd_antigravity_weekly", "Show Antigravity usage grouped by 7-day quota week",
     "week"),
    ("session", "cmd_antigravity_session", "Show Antigravity usage grouped by session",
     "session"),
)


def _build_antigravity_parser(subparsers, name, *, help_text, xref=None):
    """Build the `antigravity` subgroup (#1144 S1 §6.10, U6, U7(c)).

    Its leaves set `antigravity_leaf=True`, which
    `invocation_includes_antigravity` reads for the data-directory overlap
    refusal (the leaves keep `dest="command"` like every subgroup). There
    are no flat `antigravity-*` aliases."""
    c = _cctally()
    group = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Antigravity-source usage reports. Totals count only calls "
                    "retained locally (a lower bound); Cost is a dated "
                    "API-equivalent list price, not a subscription charge.",
    )
    sub = group.add_subparsers(dest="command", required=True, metavar="<command>")
    for leaf, attr, leaf_help, unit in _ANTIGRAVITY_LEAVES:
        p = sub.add_parser(
            leaf,
            help=leaf_help,
            formatter_class=CLIHelpFormatter,
            description=f"{leaf_help}.\n\nDrop-in for `ccusage antigravity {leaf}`.",
            epilog=textwrap.dedent(f"""\
                Examples:
                  cctally antigravity {leaf} --since 20261101
                  cctally antigravity {leaf} --json
                  cctally antigravity {leaf} --no-sync
            """),
        )
        _add_since_until_args(
            p, metavar_since="YYYY-MM-DD", metavar_until="YYYY-MM-DD",
            help_since="Filter from date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).",
            help_until="Filter until date (inclusive; accepts YYYY-MM-DD or YYYYMMDD).")
        if leaf == "session":
            _add_session_args(p, id_help="sessionId or conversationKey of --json")
        else:
            p.add_argument("-b", "--breakdown", action="store_true",
                           help="Show per-model sub-rows.")
        p.add_argument("-o", "--order", choices=("asc", "desc"), default="asc",
                       help=f"Sort direction by {unit} (default: asc).")
        if leaf == "weekly":
            _add_calendar_weeks_arg(p)
            p.add_argument(
                "--bucket", default=None, choices=("gemini-weekly", "3p-weekly"),
                help="Show only this weekly limit.")
            p.add_argument(
                "--profile", default=None, metavar="KEY_PREFIX",
                help="Show only this agy profile, by its profileKey prefix.")
            p.add_argument(
                "--account", metavar="REF", default=None,
                help="Show only this Antigravity account (label, unique "
                     "account-key prefix, or 'unattributed').")
        _add_antigravity_shared_args(p)
        _add_no_projects_arg(p)
        p.add_argument("--config", default=None, metavar="PATH",
                       help="Read configuration from PATH without writing it.")
        _add_share_args(p)
        p.set_defaults(func=getattr(c, attr), antigravity_leaf=True,
                       antigravity_command=f"antigravity {leaf}")
    # I6, #1278: the analytics leaves are the flat analytics commands pinned
    # to `--source antigravity`, with the Codex leaf help worded for
    # Antigravity. A leaf exists exactly where its source set admits it.
    for leaf, builder, leaf_help in (
            ("project", _build_project_parser,
             "Roll Antigravity usage up by qualified project"),
            ("diff", _build_diff_parser,
             "Compare Antigravity usage between two windows"),
            ("range-cost", _build_range_cost_parser,
             "Compute Antigravity USD cost for a time range"),
            ("cache-report", _build_cache_report_parser,
             "Show Antigravity cache-read analytics"),
            ("report", _build_report_parser,
             "Show Antigravity quota cycles beside their spend"),
            ("explain", _build_explain_parser,
             "Explain where locally retained Antigravity usage went")):
        if "antigravity" not in (
                REPORT_SOURCES if leaf == "report" else ANALYTICS_SOURCES):
            continue
        p = builder(sub, leaf, help_text=leaf_help, fixed_source="antigravity")
        p.set_defaults(antigravity_leaf=True,
                       antigravity_command=f"antigravity {leaf}")
    _build_antigravity_percent_breakdown_parser(
        sub, "percent-breakdown",
        help_text="Show per-percent Antigravity cost milestones for a quota cycle")
    _build_antigravity_quota_parser(
        sub, "quota", help_text="Show Antigravity quota from the agy status line")
    return group


def _build_antigravity_percent_breakdown_parser(subparsers, name, *, help_text):
    """Build `cctally antigravity percent-breakdown` (canonical weekly/cycle
    per-percent table matching Claude and Codex `percent-breakdown`)."""
    import _lib_antigravity_quota
    c = _cctally()
    p = subparsers.add_parser(
        name, help=help_text, formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            """\
            Per-percent cumulative and marginal Antigravity cost milestones for
            one quota cycle, rendered in the same canonical table design as
            `cctally percent-breakdown` and `cctally codex percent-breakdown`.

            Defaults to the active `gemini-weekly` cycle and syncs local
            Antigravity conversation stores before summing milestone costs.
            Use `--sync` to also capture a live quota snapshot via
            `agy usage --json` before rendering.

            Examples:
              cctally antigravity percent-breakdown
              cctally antigravity percent-breakdown --sync
              cctally antigravity percent-breakdown --bucket 3p-weekly
              cctally antigravity percent-breakdown --reset-at 2027-01-04T06:57:20Z
              cctally antigravity percent-breakdown --segment 0
              cctally antigravity percent-breakdown --json
            """
        ),
    )
    p.add_argument(
        "--bucket", default="gemini-weekly",
        choices=_lib_antigravity_quota.BUCKET_IDS,
        help="Quota bucket to break down (default: gemini-weekly).")
    p.add_argument(
        "--reset-at", default=None, metavar="ISO-8601",
        help="Select a retained cycle by reset timestamp (date-only is "
             "rejected; naive means UTC). Defaults to the active cycle.")
    _add_antigravity_segment_arg(p)
    p.add_argument(
        "--profile", default=None, metavar="KEY_PREFIX",
        help="Select one agy profile by its profileKey prefix.")
    p.add_argument(
        "--account", metavar="REF", default=None,
        help="Scope output to one Antigravity account (label, unique "
             "account-key prefix, or 'unattributed').")
    p.add_argument(
        "--sync", action="store_true",
        help="Capture current quota via `agy usage --json` before rendering.")
    p.add_argument(
        "--config", default=None, metavar="PATH",
        help="Read display settings from PATH for this invocation only.")
    _add_tz_arg(p)
    _add_no_color_arg(p)
    p.add_argument(
        "--json", action="store_true",
        help="Emit stamped schemaVersion:2 JSON.")
    p.set_defaults(func=c.cmd_antigravity_percent_breakdown,
                   antigravity_leaf=True,
                   antigravity_command="antigravity percent-breakdown")
    return p


def _antigravity_segment(value: str) -> "int | str":
    if value == "all":
        return value
    if value.isascii() and value.isdigit():
        return int(value)
    raise argparse.ArgumentTypeError(
        f"invalid value {value!r}: use a segment number, from 0, or all")


def _add_antigravity_segment_arg(parser) -> None:
    parser.add_argument(
        "--segment", default=None, type=_antigravity_segment, metavar="N|all",
        help="Show one part of a week in which the quota was reset, counted "
             "from 0, or every part. Defaults to the last one.")


def _add_antigravity_quota_common_args(parser) -> None:
    """The shared selectors and reporting flags of the Antigravity quota
    leaves (#1145 S2 §6.9): the profile, bucket and account narrow the
    selection and never sum."""
    import _lib_antigravity_quota
    parser.add_argument(
        "--profile", default=None, metavar="KEY_PREFIX",
        help="Select one agy profile by its profileKey prefix.")
    parser.add_argument(
        "--bucket", default=None, choices=_lib_antigravity_quota.BUCKET_IDS,
        help="Select one quota bucket (pool and window).")
    parser.add_argument(
        "--no-sync", action="store_true",
        help="Read stored readings without first draining pending status-line "
             "receipts.")
    parser.add_argument(
        "--config", default=None, metavar="PATH",
        help="Read display settings from PATH for this invocation only.")
    _add_tz_arg(parser, utc_default=True)
    _add_no_color_arg(parser)
    parser.add_argument(
        "--json", action="store_true", help="Emit stamped schemaVersion:1 JSON.")
    parser.add_argument(
        "--account", metavar="REF", default=None,
        help="Scope output to one Antigravity account (label, unique "
             "account-key prefix, or 'unattributed'). Ambiguous or unknown ref "
             "exits 2.")


def _build_antigravity_quota_parser(subparsers, name, *, help_text):
    """Build `cctally antigravity quota …` (#1145 S2 §6.9)."""
    c = _cctally()
    quota = subparsers.add_parser(
        name, help=help_text, formatter_class=CLIHelpFormatter,
        description=(
            "Antigravity quota history, current status, forecast, reset blocks "
            "and percent crossings, from readings the agy CLI status line "
            "provides (`cctally setup --antigravity`). Each pool and window "
            "stays separate; percentages are never combined."))
    leaves = quota.add_subparsers(dest="quota_command", required=True,
                                  metavar="<command>")
    since_until = dict(
        metavar_since="DATE_OR_ISO", metavar_until="DATE_OR_ISO",
        help_since="Inclusive start; date-only is read in --tz, else in display.tz.",
        help_until="Exclusive end; date-only is read in --tz, else in display.tz.")
    for leaf, leaf_help, as_of, ranged in (
            ("history", "Show stored quota readings per pool and window", False, True),
            ("statusline", "Show one segment per pool and window", True, False),
            ("forecast", "Forecast each pool and window's current cycle", True, False),
            ("blocks", "Show one block per quota cycle", False, True),
            ("breakdown", "Show one quota cycle's percent crossings", False, False)):
        p = leaves.add_parser(leaf, help=leaf_help, formatter_class=CLIHelpFormatter)
        if ranged:
            _add_since_until_args(p, **since_until)
        if as_of:
            p.add_argument(
                "--as-of", default=None, metavar="ISO-8601",
                help="Read stored readings at this instant (naive means UTC).")
        _add_antigravity_quota_common_args(p)
        if leaf == "breakdown":
            _add_quota_window_args(
                p, "A reset of the cycle, as `quota blocks` prints it; date-only "
                   "is rejected and naive means UTC.")
            _add_antigravity_segment_arg(p)
            for action in p._actions:
                if action.dest == "bucket":
                    action.required = True
                elif action.dest == "json":
                    action.help = "Emit stamped schemaVersion:2 JSON."
        p.set_defaults(func=c.cmd_antigravity_quota, antigravity_leaf=True,
                       antigravity_command=f"antigravity quota {leaf}")
    p = leaves.add_parser(
        "reset", help="List, add or remove resets inside a quota window",
        formatter_class=CLIHelpFormatter,
        description=(
            "List the resets that cctally found inside quota windows, add one "
            "that it could not prove, or take one back. A change is only shown "
            "until you add --yes. It corrects every quota view; no alert is "
            "sent for earlier readings."),
        epilog=textwrap.dedent("""\
            Examples:
              cctally antigravity quota reset
              cctally antigravity quota reset --bucket gemini-weekly --at 2027-01-04T06:57:20Z
              cctally antigravity quota reset --remove ID --yes
              cctally antigravity quota reset --restore ID --yes
        """))
    change = p.add_argument_group("changes")
    change.add_argument(
        "--at", default=None, metavar="ISO-8601",
        help="Add the reset whose first lower reading was captured at this time, "
             "as `history` prints it. Needs --bucket.")
    change.add_argument("--remove", default=None, metavar="ID",
                        help="Take a reset back.")
    change.add_argument("--restore", default=None, metavar="ID",
                        help="Put a removed reset back.")
    change.add_argument("--yes", action="store_true", help="Write the change.")
    change.add_argument("--dry-run", action="store_true",
                        help="Show the change without writing it (the default).")
    _add_antigravity_quota_common_args(p)
    p.set_defaults(func=c.cmd_antigravity_quota, antigravity_leaf=True,
                   antigravity_command="antigravity quota reset")
    return quota


def _build_config_parser(subparsers, name, *, help_text, xref=None):
    """Build the `config` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    cfg_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        # The key count is interpolated from the runtime tuple, never
        # written as a literal: a frozen number is exactly the drift #513
        # exists to remove, and the next key added would make this text
        # wrong with no check to catch it.
        description=textwrap.dedent("""\
                    Manage cctally user preferences in ~/.local/share/cctally/config.json.

                    Commonly set keys:
                      display.tz       Display timezone. Values: 'local' (default; host
                                       zone via the OS locale), 'utc', or any IANA name
                                       like 'America/New_York'. Per-call --tz flag on
                                       any subcommand still wins over the persisted value.
                      alerts.enabled   Enable/disable threshold alerts (true/false).
                      dashboard.bind   Host the `dashboard` subcommand binds. Values:
                                       'loopback' (default; binds 127.0.0.1 —
                                       loopback-only), 'lan' (binds 0.0.0.0 —
                                       LAN-accessible), or any literal IP / hostname.

                    Those three are a sample, not the set. {count} keys are settable in
                    total; run `cctally config get` to list every one with its current
                    value, or see docs/commands/config.md for values, defaults, and
                    which keys the dashboard can write.

                    Examples:
                      cctally config get
                      cctally config get display.tz
                      cctally config set display.tz America/New_York
                      cctally config set dashboard.bind lan
                      cctally config unset dashboard.bind
                """).format(count=len(c.ALLOWED_CONFIG_KEYS)),
    )
    cfg_sub = cfg_p.add_subparsers(dest="action", required=True)
    cfg_get = cfg_sub.add_parser("get", help="Print current value(s)")
    cfg_get.add_argument("key", nargs="?", help="Config key (omit to list all)")
    cfg_get.add_argument("--json", dest="emit_json", action="store_true",
                         help="Emit JSON instead of key=value lines.")
    cfg_get.set_defaults(func=c.cmd_config)
    cfg_set = cfg_sub.add_parser("set", help="Set a config value")
    cfg_set.add_argument("key", help="Config key")
    cfg_set.add_argument("value", help="New value")
    cfg_set.add_argument("--json", dest="emit_json", action="store_true",
                         help="Emit JSON instead of key=value confirmation.")
    cfg_set.set_defaults(func=c.cmd_config)
    cfg_unset = cfg_sub.add_parser("unset", help="Remove a config override")
    cfg_unset.add_argument("key", help="Config key")
    cfg_unset.set_defaults(func=c.cmd_config)

def _build_telemetry_parser(subparsers, name, *, help_text, xref=None):
    """Build the `telemetry` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    tele_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent("""\
                    Anonymous install-count telemetry: what it sends, and how to opt out.

                    cctally sends, at most once a day, a minimal beat: a one-way
                    month-rotating token (never your install id), the client version,
                    and a coarse OS family (macos/linux/windows/other). No IP, no
                    username, no paths, no session content ever leaves the machine.

                    Actions:
                      (none)   Show the current state, resolved reason, what gets sent,
                               and the token that would be used this month.
                      on       Enable telemetry (sets telemetry.enabled = true).
                      off      Disable telemetry (sets telemetry.enabled = false).
                      reset    Discard the local install id and mint a fresh one.

                    It is also disabled by CCTALLY_DISABLE_TELEMETRY=1, the DO_NOT_TRACK
                    convention, and in dev checkouts.

                    Examples:
                      cctally telemetry
                      cctally telemetry --json
                      cctally telemetry off
                      cctally telemetry on
                      cctally telemetry reset
                """),
    )
    tele_p.add_argument(
        "action", nargs="?", choices=("on", "off", "reset"),
        help="on|off|reset (omit to show current status).",
    )
    tele_p.add_argument(
        "--json", dest="json", action="store_true",
        help="Emit the status as JSON (status output only).",
    )
    tele_p.set_defaults(func=c.cmd_telemetry)

def _build_account_parser(subparsers, name, *, help_text, xref=None):
    """Build the `account` parser (registered via _REGISTRATION; #341 Task 3).

    ``list`` / ``show <ref>`` / ``label <ref> <name>`` over the accounts
    registry. Call-time ``c = _cctally()`` binding, mirroring the config/db
    nested-subcommand shape.
    """
    c = _cctally()
    acct_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent("""\
                    Inspect the per-provider account registry (multi-account, #341).

                    cctally observes which Claude, Codex or Antigravity account each
                    usage sample was written under (from the provider's own on-disk
                    credential state; for Antigravity, from the agy reading itself)
                    and records milestones/quota/alerts per account. This subcommand
                    lists the observed accounts, shows one account's identity +
                    attribution summary, and sets a durable friendly label.

                    A <ref> is resolved case-insensitively by label, then email, then
                    a unique account-key prefix; the literal 'unattributed' is accepted
                    for the pre-feature / unresolved bucket. An ambiguous or unknown ref
                    exits 2 with the candidate keys on stderr.

                    Actions:
                      list            List every observed account (add --json for the
                                      stamped-first camelCase envelope).
                      show <ref>      Show one account's identity + attribution summary.
                      label <ref> <name>
                                      Set a durable user label (survives db rebuild).
                      attribute <ref> --since <iso> [--until <iso>]
                                      Attribute already-recorded Codex quota windows
                                      and spend to a known Codex account. Previews by
                                      default; --yes applies; --retract withdraws.

                    Examples:
                      cctally account list
                      cctally account list --json
                      cctally account show work@example.com
                      cctally account label 3f2a1b work
                      cctally account attribute work --since 2025-12-01T00:00:00Z
                      cctally account attribute work --since 2025-12-01T00:00:00Z --yes
                """),
    )
    acct_sub = acct_p.add_subparsers(dest="account_action", required=True)
    acct_list = acct_sub.add_parser("list", help="List observed accounts")
    acct_list.add_argument("--json", dest="emit_json", action="store_true",
                           help="Emit the stamped-first camelCase JSON envelope.")
    acct_list.set_defaults(func=c.cmd_account)
    acct_show = acct_sub.add_parser("show", help="Show one account's detail")
    acct_show.add_argument("ref", help="Account ref (label / email / key prefix)")
    acct_show.add_argument("--json", dest="emit_json", action="store_true",
                           help="Emit the stamped-first camelCase JSON envelope.")
    acct_show.set_defaults(func=c.cmd_account)
    acct_label = acct_sub.add_parser("label", help="Set a durable account label")
    acct_label.add_argument("ref", help="Account ref (label / email / key prefix)")
    acct_label.add_argument("label", help="New label")
    acct_label.set_defaults(func=c.cmd_account)
    acct_attr = acct_sub.add_parser(
        "attribute",
        help="Attribute recorded Codex windows and spend to an account",
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent("""\
            Attribute already-recorded Codex quota windows and spend to a known
            Codex account (#500).

            Codex only. A Claude ref is rejected, and so is the literal
            'unattributed' — attributing data TO the sentinel is not a fact an
            operator can assert.

            --since is required and --until optional; both are timezone-aware ISO
            instants normalized to UTC, and the range is half-open [since, until).
            A naive value is a usage error. An omitted --until means "up to now".

            Attribution is asserted per WHOLE physical window group. A group the
            range covers only partially is refused rather than split; widen the
            range and rerun.

            Preview is the default and writes nothing. --yes applies, all or
            nothing over the groups the range could have meant: a partial_group,
            native_account_conflict, assertion_conflict or spend_account_conflict
            refusal stops the whole run and nothing is written. A group that is
            not account weekly quota (not_weekly, model_scoped) is reported as
            refused and left alone WITHOUT blocking the rest, because a time
            range selected it rather than you naming it.

            --retract withdraws assertions instead, selecting over the durable
            assertion records rather than over observations, so a dormant or split
            assertion can still be tombstoned.

            Exit codes: 0 preview / empty selection / no-op / successful apply;
            2 every validation failure and every refusal; 3 operational failure.

            Examples:
              cctally account attribute work --since 2025-12-01T00:00:00Z
              cctally account attribute work --since 2025-12-01T00:00:00Z \\
                  --until 2026-07-01T00:00:00Z --yes
              cctally account attribute work --since 2025-12-01T00:00:00Z \\
                  --retract --yes
        """),
    )
    acct_attr.add_argument("ref", help="Codex account ref (label / email / key prefix)")
    acct_attr.add_argument(
        "--since", dest="since", required=True,
        help="Inclusive start, timezone-aware ISO instant (required).")
    acct_attr.add_argument(
        "--until", dest="until",
        help="Exclusive end, timezone-aware ISO instant (default: now).")
    acct_attr.add_argument(
        "--retract", dest="retract", action="store_true",
        help="Withdraw matching assertions instead of recording one.")
    acct_attr.add_argument(
        "--yes", dest="yes", action="store_true",
        help="Apply the plan (default is a preview that writes nothing).")
    acct_attr.add_argument("--json", dest="emit_json", action="store_true",
                           help="Emit the stamped-first camelCase JSON envelope.")
    acct_attr.set_defaults(func=c.cmd_account)


def _build_alerts_parser(subparsers, name, *, help_text, xref=None):
    """Build the `alerts` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    p_alerts = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent("""\
                    Manage cctally threshold alerts.

                    Subcommands:
                      test    Send a synthetic test alert through the dispatch
                              pipeline (osascript spawn + alerts.log line). Logs
                              with mode=test so it doesn't pollute real-alert
                              history.

                    Examples:
                      cctally alerts test
                      cctally alerts test --axis five-hour --threshold 95
                """),
    )
    alerts_sub = p_alerts.add_subparsers(dest="alerts_command", required=True)
    p_alerts_test = alerts_sub.add_parser(
        "test",
        help="Send a synthetic test alert through the dispatch pipeline",
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent("""\
            Send a synthetic test alert end-to-end through the alert
            dispatch pipeline.

            Builds a fake payload using the same content builders the
            real-alert path uses, then routes through the same osascript
            spawn and alerts.log writer as production. Distinguishes
            itself from real threshold-crossing alerts by writing the
            alerts.log line with mode=test (5th tab-delimited field) —
            no DB writes, no envelope mutation, so it cannot pollute
            real-alert history.

            Use this to verify Notification Center delivery is working
            (osascript present, notifications enabled, no Do Not Disturb)
            without waiting for a real percent crossing.

            Exit codes:
              0  alert was queued (osascript spawned successfully)
              1  osascript missing on this host (not macOS, or binary unavailable)
              2  --threshold out of [1, 100] range
              3  other spawn error (PermissionError, OSError, etc.)

            Examples:
              cctally alerts test
              cctally alerts test --axis five-hour --threshold 95
              cctally alerts test --axis budget --threshold 100
              cctally alerts test --axis project-budget --threshold 100
              cctally alerts test --axis codex-budget --threshold 100
              cctally alerts test --axis projected --metric budget_usd
              cctally alerts test --axis projected --metric codex_budget_usd
              cctally alerts test --axis quota --threshold 90
              cctally alerts test --axis meter-rate-change
              cctally alerts test --axis antigravity-quota --threshold 90
              cctally alerts test --axis antigravity-budget --threshold 100
        """),
    )
    p_alerts_test.add_argument(
        "--axis",
        choices=[
            "weekly", "five-hour", "budget", "project-budget", "codex-budget",
            "projected", "quota", "meter-rate-change", "antigravity-quota",
            "antigravity-budget",
        ],
        default="weekly",
        help="Alert axis to simulate: weekly subscription window, 5h block, "
             "equiv-$ budget, per-project equiv-$ budget, Codex budget, "
             "projected-pace, Codex quota, a metering-rate change, "
             "Antigravity quota or Antigravity budget (default: weekly).",
    )
    p_alerts_test.add_argument(
        "--threshold",
        type=int,
        default=None,
        help="Threshold percent (1-100, default: 90). Not accepted with "
             "--axis meter-rate-change, which has no percentage threshold.",
    )
    p_alerts_test.add_argument(
        "--metric",
        choices=["weekly_pct", "budget_usd", "codex_budget_usd"],
        default="weekly_pct",
        help="For --axis projected: which projected metric to preview "
             "(default: weekly_pct).",
    )
    p_alerts_test.set_defaults(func=c.cmd_alerts_test)

def _build_setup_parser(subparsers, name, *, help_text, xref=None):
    """Build the `setup` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    sp = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Install cctally for local providers by adding Claude hook entries
                    to ~/.claude/settings.json and native Codex handlers to every
                    configured Codex home (all additive and idempotent). Also create
                    user-facing symlinks under ~/.local/bin/.

                    Modes (mutually exclusive):
                      cctally setup                    # install (default)
                      cctally setup --dry-run          # show planned changes, change nothing
                      cctally setup --status           # report current install state
                      cctally setup --uninstall        # remove hooks + symlinks (keep data)
                      cctally setup --uninstall --purge   # also wipe cctally's data folder
                      cctally setup --data-dir <folder>   # install, and keep the data there

                    Antigravity (opt-in):
                      cctally setup --antigravity          # record agy quota from its status line
                      cctally setup --antigravity-hooks    # record App/IDE quota via global hooks
                      cctally setup --antigravity[-hooks] --status | --dry-run | --uninstall
                    """
                ),
    )
    sp.add_argument("--antigravity", action="store_true",
                    help="Install, inspect or remove agy's status-line registration "
                         "instead of the Claude/Codex setup")
    sp.add_argument("--antigravity-hooks", action="store_true",
                    dest="antigravity_hooks",
                    help="Install, inspect or remove global Antigravity App/IDE "
                         "quota hooks (~/.gemini/config/hooks.json)")
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="Report current install state")
    mode.add_argument("--uninstall", action="store_true",
                      help="Remove hooks + symlinks (keep data unless --purge)")
    mode.add_argument("--dry-run", action="store_true", dest="dry_run",
                      help="Show planned changes without modifying anything")
    sp.add_argument("--purge", action="store_true",
                    help="With --uninstall: also wipe cctally's data folder")
    sp.add_argument("--data-dir", metavar="FOLDER", dest="data_dir",
                    help="Install only: keep the data in FOLDER, for example on another "
                         "disk. Data that is already there is used. To move existing "
                         "data, use `cctally data-dir move`")
    sp.add_argument("--yes", "-y", action="store_true",
                    help="Skip confirmations")
    sp.add_argument("--json", action="store_true",
                    help="Emit machine-readable output")
    sp.add_argument("--force-dev", action="store_true", dest="force_dev",
                    help="Allow setup to run from a dev checkout (writes "
                         "dev-pointing hooks into ~/.claude/settings.json)")
    mig_group = sp.add_mutually_exclusive_group()
    mig_group.add_argument(
        "--migrate-legacy-hooks", action="store_true", dest="migrate_legacy_hooks",
        help="Auto-accept the legacy-bespoke-hook migration prompt (install only).",
    )
    mig_group.add_argument(
        "--no-migrate-legacy-hooks", action="store_true", dest="no_migrate_legacy_hooks",
        help="Auto-skip the legacy-bespoke-hook migration prompt (install only).",
    )
    sp.set_defaults(func=c.cmd_setup)

def _build_data_dir_parser(subparsers, name, *, help_text, xref=None):
    """Build the `data-dir` parser (#1001): the bare form reports, `move` moves."""
    c = _cctally()
    parser = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            """\
            Show where cctally keeps its data, or move the data to another folder
            or disk.

              cctally data-dir                          # show the folder and any kept copies
              cctally data-dir move <folder>            # preview a move, change nothing
              cctally data-dir move <folder> --yes      # move
              cctally data-dir move --default --yes     # move back to ~/.local/share/cctally

            A move to another disk copies the data, checks every byte, and keeps the
            original until you remove it. Stop a running dashboard first. To choose the
            folder of a new installation, use `cctally setup --data-dir <folder>`.
            """
        ),
    )
    parser.add_argument("--json", action="store_true", dest="emit_json",
                        help="Emit machine-readable output")
    actions = parser.add_subparsers(dest="data_dir_action", metavar="move")
    move = actions.add_parser(
        "move",
        help="Preview or run a move of the data folder",
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            """\
            Move cctally's data. Without --yes this only shows what would happen and
            what stands in the way.

            Exit codes: 0 done or nothing in the way, 2 unsuitable folder or wrong
            usage, 3 refused because of the current state, or failed.
            """
        ),
    )
    move.add_argument("target", nargs="?", metavar="FOLDER",
                      help="The new data folder. The folder above it has to exist")
    move.add_argument("--default", action="store_true", dest="to_default",
                      help="Move back to ~/.local/share/cctally")
    move.add_argument("--yes", "-y", action="store_true", help="Move now")
    move.add_argument("--json", action="store_true", dest="emit_json",
                      default=argparse.SUPPRESS, help="Emit machine-readable output")
    move.set_defaults(func=c.cmd_data_dir)
    parser.set_defaults(func=c.cmd_data_dir)

def _build_transcript_parser(subparsers, name, *, help_text, xref=None):
    """Build the `transcript` parser (#281 S4) — nested export|search subgroup,
    following the `db` subgroup precedent (call-time `c = _cctally()` binding,
    both sub-actions dispatch to `c.cmd_transcript` on `transcript_action`)."""
    c = _cctally()
    t_parser = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            """\
            Export or search conversation transcripts.

            Subcommands:
              export   Whole-session Markdown. ANONYMIZED BY DEFAULT (observed
                       project paths/labels, home dir, and username → project-N/
                       ~/user, plus documented secret patterns redacted). --raw
                       disables the whole scrub, byte-identical to the dashboard's
                       raw export. Best-effort over KNOWN tokens — review before
                       sharing (see docs/commands/transcript.md).
              search   Cross-session FTS/LIKE search. Output is RAW (a navigation
                       surface, not a sharing artifact).

            Examples:
              cctally transcript export <session-id>
              cctally transcript export <session-id> --scope chat --raw
              cctally transcript export <session-id> -o session.md
              cctally transcript search "reset window"
              cctally transcript search needle --kind prompts --json
            """
        ),
        epilog="See docs/commands/transcript.md for exit codes + the exact "
               "is/isn't-covered redaction list.",
    )
    t_sub = t_parser.add_subparsers(dest="transcript_action", required=True)

    t_export = t_sub.add_parser(
        "export", help="Export a whole session as Markdown (anonymized by default)",
        formatter_class=CLIHelpFormatter)
    t_export.add_argument("session_id", metavar="ID",
                          help="A Claude sessionId or a v1. conversation key "
                               "(Codex conversations use the v1. key)")
    t_export.add_argument(
        "--scope", choices=("all", "prompts", "chat", "recipe"), default="all",
        help="Which slice to export (default: all; Codex accepts only 'all')")
    t_export.add_argument(
        "--raw", action="store_true",
        help="Disable the whole scrub (identity + secrets); byte-identical to "
             "the dashboard raw export")
    t_export.add_argument(
        "--speed", choices=("auto", "standard", "fast"), default=None,
        help="Codex service tier for per-turn cost (default: auto). Applies only "
             "to Codex (v1.) conversations; an explicit value on any other ref "
             "is a usage error")
    t_export.add_argument(
        "--account", metavar="REF", default=None,
        help="Restrict the export to one account (label, email, or key prefix)")
    t_export.add_argument(
        "-o", "--output", metavar="PATH", default=None,
        # Own destination (#1178): `main` runs `_share_validate_args` for
        # every subcommand, and it refuses a truthy `args.output` without
        # `--format`. Keep this flag off the share destinations.
        dest="transcript_output",
        help="Write to PATH instead of stdout (same exact bytes)")
    t_export.set_defaults(func=c.cmd_transcript)

    t_search = t_sub.add_parser(
        "search", help="Search transcripts across sessions (raw output)",
        formatter_class=CLIHelpFormatter)
    t_search.add_argument("query", metavar="QUERY", help="Search text")
    t_search.add_argument(
        "--source", choices=TRANSCRIPT_SOURCES, default="claude",
        help="Which provider's conversations to search (default: claude)")
    t_search.add_argument(
        "--account", metavar="REF", default=None,
        help="Restrict search to one account (label, email, or key prefix)")
    t_search.add_argument(
        "--kind",
        choices=("all", "prompts", "assistant", "tools", "thinking",
                 "title", "files"),
        default="all", help="Search facet (default: all)")
    t_search.add_argument("--limit", type=int, default=50,
                          help="Max results (default: 50)")
    t_search.add_argument("--offset", type=int, default=0,
                          help="Result offset for pagination (default: 0; "
                               "Claude only — Codex paginates with --cursor)")
    t_search.add_argument("--cursor", default=None, metavar="TOKEN",
                          help="Cursor from a prior nextCursor: the next page "
                               "with --source codex, or the rest of a Claude "
                               "search that stopped early")
    t_search.add_argument("--project", action="append", default=None,
                          metavar="LABEL",
                          help="Filter by project label (repeatable)")
    t_search.add_argument("--model", action="append", default=None,
                          metavar="FAMILY",
                          help="Filter by model family (repeatable)")
    t_search.add_argument("--date-from", dest="date_from", default=None,
                          metavar="YYYY-MM-DD",
                          help="Only sessions on/after this date (display tz)")
    t_search.add_argument("--date-to", dest="date_to", default=None,
                          metavar="YYYY-MM-DD",
                          help="Only sessions on/before this date (display tz)")
    t_search.add_argument("--cost-min", dest="cost_min", type=float, default=None,
                          metavar="USD", help="Min session cost")
    t_search.add_argument("--cost-max", dest="cost_max", type=float, default=None,
                          metavar="USD", help="Max session cost")
    t_search.add_argument("--rebuild-min", dest="rebuild_min", type=int,
                          default=None, metavar="N",
                          help="Min cache-rebuild count")
    t_search.add_argument("--json", action="store_true", dest="json",
                          help="Emit JSON (schemaVersion: 1)")
    t_search.set_defaults(func=c.cmd_transcript)


def _build_db_parser(subparsers, name, *, help_text, xref=None):
    """Build the `db` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    db_parser = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Inspect and manage cctally's SQLite migration state.

                    Subcommands:
                      status   List migrations + applied/pending/failed/skipped
                               state across stats.db and cache.db. Glyphs:
                                 ✓ applied   ✗ failed   · pending   ~ skipped
                      skip     Mark a migration as skipped (manual poison-pill
                               escape — bypass an offending migration).
                      unskip   Remove a skip mark; the migration runs on next
                               open.

                    Migration names accept either bare ("003_…") or qualified
                    ("stats.db:003_…" / "cache.db:003_…") forms. Bare names are
                    rejected with exit 2 if the same NNN_… exists in both
                    registries.

                    Examples:
                      cctally db status
                      cctally db status --json
                      cctally db skip 003_merge_5h_block_duplicates_v1 --reason "perf hot"
                      cctally db unskip stats.db:003_merge_5h_block_duplicates_v1
                    """
                ),
    )
    db_sub = db_parser.add_subparsers(dest="db_action", required=True)
    db_status = db_sub.add_parser(
        "status",
        help="List migrations + applied/pending/failed/skipped state",
    )
    db_status.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON to stdout",
    )
    db_status.set_defaults(func=c.cmd_db_status)
    db_skip = db_sub.add_parser(
        "skip",
        help="Mark a migration as skipped",
    )
    db_skip.add_argument(
        "name",
        help="Migration name (NNN_… or stats.db:NNN_… / cache.db:NNN_…)",
    )
    db_skip.add_argument(
        "--reason",
        help="Free-text reason (shown in db status)",
    )
    db_skip.set_defaults(func=c.cmd_db_skip)
    db_unskip = db_sub.add_parser(
        "unskip",
        help="Remove a skip mark; migration runs on next open",
    )
    db_unskip.add_argument(
        "name",
        help="Migration name (NNN_… or qualified)",
    )
    db_unskip.set_defaults(func=c.cmd_db_unskip)
    db_recover = db_sub.add_parser(
        "recover",
        help="Revert a version-ahead cache.db to the known schema head (#145; "
             "--db stats is retired — use `db rebuild --db stats`)",
    )
    db_recover.add_argument(
        "--db",
        required=True,
        choices=("cache", "stats"),
        help="Which DB to recover (stats is retired; rebuild it instead)",
    )
    db_recover.add_argument(
        "--yes",
        action="store_true",
        help=(
            "No longer required: --db stats is retired because stats.db is a "
            "disposable index rebuilt from the journal (use `db rebuild --db "
            "stats`); a pre-cutover install whose stats.db may be the only "
            "copy of its history is repaired with `db repair --db stats --yes`"
        ),
    )
    db_recover.set_defaults(func=c.cmd_db_recover)
    db_rebuild = db_sub.add_parser(
        "rebuild",
        help="Rebuild stats.db from the append-only journal (disposable index)",
    )
    db_rebuild.add_argument(
        "--db",
        required=True,
        choices=("stats",),
        help="Database to rebuild (stats only; rebuild cache.db via cache-sync)",
    )
    db_rebuild.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON to stdout",
    )
    db_rebuild.set_defaults(func=c.cmd_db_rebuild)
    db_unblock = db_sub.add_parser(
        "unblock",
        help="Clear what an interrupted stats.db repair or recovery left "
             "behind; never changes a stats.db that has data",
    )
    db_unblock.add_argument(
        "--db",
        required=True,
        choices=("stats",),
        help="Database to unblock (stats only)",
    )
    db_unblock.add_argument(
        "--json",
        action="store_true",
        help="Emit schemaVersion 1 JSON to stdout",
    )
    db_unblock.set_defaults(func=c.cmd_db_unblock)
    db_rederive = db_sub.add_parser(
        "rederive",
        help="Preview or apply an append-only correction plan from retained truth",
    )
    db_rederive.add_argument(
        "--family",
        required=True,
        help="Closed derivation family to re-run (initially: claude-usage)",
    )
    db_rederive.add_argument(
        "--yes",
        action="store_true",
        help="Append the correction batch and rebuild stats.db (default: preview)",
    )
    db_rederive.add_argument(
        "--reviewed-weekly-decisions",
        metavar="PATH",
        help="Review exact Claude weekly observations from a pinned manifest",
    )
    db_rederive.add_argument(
        "--json",
        action="store_true",
        help="Emit schemaVersion 1 JSON to stdout",
    )
    db_rederive.set_defaults(func=c.cmd_db_rederive)
    db_journal_repair = db_sub.add_parser(
        "journal-repair",
        help="Preview or acknowledge exact structural journal violations",
    )
    db_journal_repair.add_argument(
        "--violation",
        action="append",
        default=[],
        metavar="FINGERPRINT",
        help="Exact violation fingerprint to acknowledge (repeatable)",
    )
    db_journal_repair.add_argument(
        "--yes",
        action="store_true",
        help="Append the audit decision and rebuild stats.db (default: preview)",
    )
    db_journal_repair.add_argument(
        "--json",
        action="store_true",
        help="Emit schemaVersion 1 JSON to stdout",
    )
    db_journal_repair.set_defaults(func=c.cmd_db_journal_repair)
    db_repair = db_sub.add_parser(
        "repair",
        help="Recover a malformed pre-cutover stats.db through a verified fresh "
             "copy (transitional — post-cutover this folds into journal auto-heal)",
    )
    db_repair.add_argument(
        "--db",
        required=True,
        choices=("stats",),
        help="Database to repair (stats only; rebuild cache.db instead)",
    )
    db_repair.add_argument(
        "--yes",
        action="store_true",
        help="Required: preserve the corrupt original, then replace stats.db",
    )
    db_repair.add_argument(
        "--busy-timeout-ms",
        dest="busy_timeout_ms",
        type=int,
        default=250,
        help=argparse.SUPPRESS,
    )
    db_repair.set_defaults(func=c.cmd_db_repair)
    db_backup = db_sub.add_parser(
        "backup",
        help="Create a consistent SQLite online-backup snapshot",
    )
    db_backup.add_argument(
        "--db",
        required=True,
        choices=("cache", "conversations", "stats"),
        help="Which DB to back up (conversations: the transcripts and "
             "accounts that only cctally still has)",
    )
    db_backup.add_argument(
        "--output",
        dest="backup_output",
        help="Destination file (default: timestamped sibling; never overwritten)",
    )
    db_backup.add_argument(
        "--busy-timeout-ms",
        dest="busy_timeout_ms",
        type=int,
        default=15000,
        help=argparse.SUPPRESS,
    )
    db_backup.set_defaults(func=c.cmd_db_backup)
    db_prune = db_sub.add_parser(
        "prune",
        help="Reclaim retained corruption evidence the policy no longer keeps",
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Reclaim the quarantine incidents, forensics bundles,
                    rebuild records and machine-written backups that the
                    configured retention policy no longer keeps.

                    Preview by default: nothing is deleted until you pass
                    --yes. Evidence cctally cannot classify is NEVER deleted,
                    in either mode, and the last surviving example of each
                    distinct damage shape is always kept, for as many shapes
                    as max_shape_examples allows.

                    The policy lives at storage.artifact_retention in
                    config.json. If it is present but malformed, this command
                    exits 2 without deleting anything.

                    Examples:
                      cctally db prune
                      cctally db prune --yes
                      cctally db prune --json
                      cctally db prune --yes --include-backups
                    """
                ),
    )
    db_prune.add_argument(
        "--yes",
        action="store_true",
        help="Apply the plan (default: preview only)",
    )
    db_prune.add_argument(
        "--include-backups",
        action="store_true",
        help="Also reclaim user-requested `cctally db backup` families",
    )
    db_prune.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON to stdout",
    )
    db_prune.set_defaults(func=c.cmd_db_prune)
    db_checkpoint = db_sub.add_parser(
        "checkpoint",
        help="Drain the WAL (TRUNCATE checkpoint) — fast, non-destructive",
    )
    db_checkpoint.add_argument(
        "--db",
        choices=("cache", "conversations", "stats"),
        default="cache",
        help="Which DB to checkpoint (default: cache)",
    )
    db_checkpoint.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON to stdout",
    )
    db_checkpoint.add_argument(
        "--busy-timeout-ms",
        dest="busy_timeout_ms",
        type=int,
        default=15000,
        help=argparse.SUPPRESS,
    )
    db_checkpoint.set_defaults(func=c.cmd_db_checkpoint)
    db_vacuum = db_sub.add_parser(
        "vacuum",
        help="Rewrite a database without its free space (VACUUM) — "
             "exclusive, never automatic",
    )
    db_vacuum.add_argument(
        "--db",
        choices=("cache", "conversations", "stats", "all"),
        default="cache",
        help="Which DB to VACUUM (default: cache)",
    )
    db_vacuum.set_defaults(func=c.cmd_db_vacuum)
    db_reindex = db_sub.add_parser(
        "reindex-search",
        help="Check the conversation search indexes and build again any that "
             "are out of date",
    )
    db_reindex.add_argument(
        "--check",
        action="store_true",
        help="Only check: exit 1 when an index is out of date, rebuild "
             "nothing",
    )
    db_reindex.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON to stdout",
    )
    db_reindex.set_defaults(func=c.cmd_db_reindex_search)


def _build_dashboard_perf_parser(subparsers, name, *, help_text, xref=None):
    """Build the `dashboard-perf` parser (#583 S1 §3.3).

    Follows the `_build_doctor_parser` shape: `c = _cctally()` is resolved
    INSIDE the function, and the parser finishes with `set_defaults`.
    """
    c = _cctally()
    p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            """\
            Read a running dashboard's tick cost, and arm its phase trace.

            Reports the publish period SEPARATELY for the Codex-active and
            Codex-idle regimes (median plus the observed range, with an
            explicit "no samples yet" for a regime that has none), the
            tick-cost breakdown with the mutually exclusive ingest and builder
            halves named, the dispatch mix, any silent Group A cache-open
            failures, and the trace state.

            --trace on/off arms or disarms the deep phase trace on the running
            process. The flip takes effect at the dashboard's next
            authoritative build, which is why the report states the requested
            and the applied state separately.

            Connects only to an IP-literal loopback host and never to a LAN
            address. A hostname is refused, `localhost` included, which is
            stricter than the endpoint itself: the server treats `localhost`
            as a loopback name and would serve it. The client refuses a name
            because it cannot verify that the resolver's answer is this
            machine.

            Exit codes: 0 on a decoded HTTP 200, 2 on argument validation
            including a non-loopback target or an out-of-range port, 3 on a
            connection, HTTP, authentication, timeout or malformed-response
            failure — including "no dashboard is running".

            See docs/commands/dashboard-perf.md.
            """
        ),
    )
    p.add_argument(
        "--host", default="127.0.0.1",
        help="Loopback IP literal of the running dashboard (default 127.0.0.1)",
    )
    p.add_argument(
        "--port", type=int, default=None,
        help="Dashboard port (default: the same default `cctally dashboard` uses)",
    )
    p.add_argument(
        "--token", default=None,
        help="Bearer token, when the dashboard minted one for LAN access",
    )
    p.add_argument(
        "--trace", choices=("on", "off"), default=None,
        help="Arm or disarm the deep phase trace on the running process",
    )
    p.add_argument(
        "--json", action="store_true",
        help="Emit machine-readable JSON to stdout (schemaVersion: 1)",
    )
    p.set_defaults(func=c.cmd_dashboard_perf)
    return p


def _build_doctor_parser(subparsers, name, *, help_text, xref=None):
    """Build the `doctor` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    doctor_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Run all read-only diagnostic checks and emit a report.

                    Categories: install, hooks, auth, db, data, safety. Each
                    category renders a severity (✓ ok / ⚠ warn / ✗ fail) and
                    actionable remediation guidance for non-OK rows.

                    By default transcripts-kept.db (transcripts and accounts
                    that nothing can rebuild) is opened but not read in full,
                    and the Integrity row says so. Add --deep to check all of
                    it for damage.

                    Exit code: 0 unless any check is FAIL (then exit 2). WARN
                    rows do not change the exit code — doctor never changes
                    your data and warn-class findings are advisories.

                    See docs/commands/doctor.md for the full check inventory
                    and JSON schema reference.
                    """
                ),
    )
    doctor_p.add_argument(
        "--json", action="store_true",
        help="Emit machine-readable JSON to stdout (schema_version: 1)",
    )
    doctor_p.add_argument(
        "--deep", action="store_true",
        help=("Also read all of transcripts-kept.db to check it for damage; "
              "this takes longer the more is archived there"),
    )
    doctor_mutex = doctor_p.add_mutually_exclusive_group()
    doctor_mutex.add_argument(
        "--quiet", "-q", action="store_true",
        help="Hide OK rows (human mode only)",
    )
    doctor_mutex.add_argument(
        "--verbose", "-v", action="store_true",
        help="Include each check's details block (human mode only)",
    )
    doctor_p.set_defaults(func=c.cmd_doctor)

def _build_pricing_check_parser(subparsers, name, *, help_text, xref=None):
    """Build the `pricing-check` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    pc_p = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Check whether cctally's embedded model pricing is stale or
                    missing, across three independently-degrading legs:

                      • coverage  (offline, all-history) — models in your cached
                        session data that cctally cannot price (Claude $0) or only
                        approximates (Codex gpt-5 fallback).
                      • drift     (network, LiteLLM) — embedded price values vs the
                        LiteLLM snapshot (direction-aware; allowlist-suppressed).
                      • existence (network, Anthropic /v1/models) — vendor models the
                        API offers that our table lacks. Maintainer-local (needs
                        OAuth); degrades to skipped/degraded otherwise.

                    Exit codes:
                      0 — no actionable findings (fully clean, OR partially/fully
                          network-degraded but nothing actionable; --json still
                          carries "status":"degraded").
                      1 — any actionable finding (a coverage gap, value drift,
                          missing-from-us, or an existence gap) — EVEN IF a network
                          leg degraded. Findings always win over degradation.
                      2 — argument/usage error.

                    "status" (ok|degraded) reports check completeness; the exit code
                    reports whether you must act. They are orthogonal.

                    See docs/commands/pricing-check.md for the JSON schema.
                    """
                ),
    )
    pc_p.add_argument(
        "--json", action="store_true",
        help="Emit machine-readable JSON to stdout (schemaVersion: 1)",
    )
    pc_p.add_argument(
        "--offline", action="store_true",
        help="Coverage only — skip both network legs (LiteLLM + /v1/models)",
    )
    pc_p.set_defaults(func=c.cmd_pricing_check)

def _build_quota_parser(subparsers, name, *, help_text, xref=None):
    """Build the metering-rate `quota` parser (#661 S1, spec section 8).

    Registered at top level and, as `claude quota rate`, in the Claude group
    (#1278); `claude quota` itself is the group of the Claude quota views.
    There is no Bash wrapper.
    """
    c = _cctally()
    q = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=_with_xref(textwrap.dedent(
            """\
            Report how much of your weekly Claude quota your usage consumes,
            computed from tokens against a budget fitted from your own
            history, and whether the provider has changed the metering rate.

            The fitted value is one effective blended rate in weighted units
            per weekly point. It is valid for the model and token blend your
            own history shows, it is NOT a provider budget, and it is the
            provider's budget minus an unmeasured, workload-dependent amount.

            Exit codes:
              0 — trustworthy result, no rate change detected.
              1 — a rate change is confirmed. Detection has its own stricter
                  gates than prediction, so this can be reported while the
                  calibration itself is still too thin to predict from.
              2 — argument or validation error.
              3 — judgment withheld: the data is unhealthy or a store is
                  unavailable.
              4 — the evidence is healthy but too thin, fragmented or
                  unstable to fit.

            See docs/commands/quota.md for the JSON schema.
            """
        ), xref),
    )
    q.add_argument(
        "--since", metavar="DATE",
        help="Ignore data before this ISO date or timestamp. It never widens "
             "the window past the supported-composition era.",
    )
    q.add_argument(
        "--watch-from", metavar="DATE",
        help="Evaluate this split date instead of scanning for one. Bypasses "
             "the scan and the multiplicity correction, never the health or "
             "fit gates. A run passing it persists nothing.",
    )
    q.add_argument(
        "--account", metavar="REF",
        help="Scope to one account (label, email or unique key prefix)",
    )
    q.add_argument(
        "--json", action="store_true",
        help="Emit machine-readable JSON to stdout (schemaVersion: 1)",
    )
    q.add_argument(
        "--reset-calibration", action="store_true",
        help="Discard the stored calibration for the selected account",
    )
    _add_no_color_arg(q)
    q.set_defaults(func=c.cmd_quota)
    return q


def _build_hook_tick_parser(subparsers, name, *, help_text, xref=None):
    """Build the `hook-tick` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    ht = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand invoked by Claude Code hooks.

                    Reads CC's hook payload from stdin, runs sync_cache, and
                    conditionally refreshes the OAuth usage cache (throttled).
                    Returns 0 unconditionally in normal mode.
                    """
                ),
    )
    ht.add_argument("--explain", action="store_true",
                    help="Run synchronously, print decision tree, exit informative code")
    ht.add_argument("--no-oauth", action="store_true",
                    help="Skip the OAuth refresh entirely (local sync only)")
    ht.add_argument("--throttle-seconds", type=float, default=None,
                    help=f"Override throttle (default {int(c.HOOK_TICK_DEFAULT_THROTTLE_SECONDS)}s)")
    ht.add_argument("--event", type=str, default=None,
                    help="Override the event name written to the log line "
                         "(used by --explain and tests)")
    ht.add_argument("--mock-oauth-response", type=str, default=None,
                    help=argparse.SUPPRESS)  # JSON string fed to mock fetch (tests only)
    ht.add_argument("--foreground", action="store_true",
                    help=argparse.SUPPRESS)  # Codex native hook wrapper
    ht.add_argument("--source", choices=HOOK_SOURCES, default="claude",
                    help=argparse.SUPPRESS)  # setup-managed native Codex hook
    ht.set_defaults(func=c.cmd_hook_tick)

def _build_preview_parser(subparsers, name, *, help_text, xref=None):
    """Build the `__preview` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    pv = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description="Internal: provision/manage the preview-channel data dir.",
    )
    pv_sub = pv.add_subparsers(dest="action", required=True)
    pv_ensure = pv_sub.add_parser("ensure", help=argparse.SUPPRESS)
    pv_ensure.add_argument("--no-refresh", action="store_true")
    pv_ensure.add_argument("--reseed", action="store_true")
    pv_ensure.set_defaults(func=c.cmd_preview)
    pv_clean = pv_sub.add_parser("clean", help=argparse.SUPPRESS)
    pv_clean.add_argument("--dry-run", action="store_true")
    pv_clean.set_defaults(func=c.cmd_preview)
    pv_status = pv_sub.add_parser("status", help=argparse.SUPPRESS)
    pv_status.set_defaults(func=c.cmd_preview)

def _build_update_parser(subparsers, name, *, help_text, xref=None):
    """Build the `update` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    sub_update = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Update cctally to the latest version (npm/brew installs only).

                    Modes:
                      cctally update                 install the latest version
                      cctally update --check         show update info without installing
                      cctally update --skip [VER]    don't remind about VER (default: latest)
                      cctally update --remind-later [DAYS]  defer the banner (default: 7)
                    """
                ),
    )
    update_modes = sub_update.add_mutually_exclusive_group()
    update_modes.add_argument(
        "--check", action="store_true",
        help="Show update info without installing",
    )
    update_modes.add_argument(
        "--skip", nargs="?", const=c.SKIP_USE_STATE_LATEST, metavar="VERSION",
        default=None,
        help="Skip a specific version (default: latest in cache)",
    )
    update_modes.add_argument(
        "--remind-later", nargs="?", type=int, const=7, metavar="DAYS",
        default=None,
        help="Defer reminders by N days (default: 7)",
    )
    sub_update.add_argument(
        "--version", metavar="X.Y.Z", default=None, dest="install_version",
        help="Install a specific version (npm only; brew has no versioned formulae)",
    )
    sub_update.add_argument(
        "--dry-run", action="store_true",
        help="Show what would happen, don't install",
    )
    sub_update.add_argument(
        "--force", action="store_true",
        help="Bypass TTL on --check (force a fresh remote fetch)",
    )
    sub_update.add_argument(
        "--json", action="store_true",
        help="Emit JSON output (mostly with --check)",
    )
    sub_update.set_defaults(func=c.cmd_update)

def _build_update_check_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_update-check` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    uc = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached version-check worker spawned
                    by `cctally update` (spec §3.6). Touches the throttle
                    marker, fetches the latest version from npm or homebrew
                    depending on install method, and writes update-state.json.
                    Always returns 0; failures are logged to update.log.
                    """
                ),
    )
    uc.set_defaults(func=c.cmd_update_check_internal)

def _build_telemetry_beat_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_telemetry-beat` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    tb = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached anonymous install-count beat
                    worker, spawned broad-but-throttled from
                    `_post_command_update_hooks` (spec 2026-07-07). A dedicated
                    worker, decoupled from `_update-check` — it touches only the
                    telemetry markers, never update-check state. Honours every
                    opt-out (CCTALLY_DISABLE_TELEMETRY / DO_NOT_TRACK / config /
                    dev checkout) via `resolve_telemetry_state`. Always returns 0;
                    failures are swallowed.
                    """
                ),
    )
    tb.set_defaults(func=c.cmd_telemetry_beat_internal)

def _build_pricing_update_parser(subparsers, name, *, help_text, xref=None):
    """Build the hidden `_pricing-update` parser (#1185)."""
    c = _cctally()
    pu = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached worker that fetches the
                    published model prices, checks them and keeps the last good
                    copy (#1185). Does nothing while pricing updates are off or
                    the last attempt is less than 6 hours old. Always returns 0;
                    pricing-update-state.json holds the outcome.
                    """
                ),
    )
    pu.set_defaults(func=c.cmd_pricing_update_internal)

def _build_codex_quota_verify_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_codex-quota-verify` parser (public #5 spec §2)."""
    c = _cctally()
    qv = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached worker that runs the Codex
                    quota projection's periodic whole-history verification
                    pass. Spawned by the Codex hook tick when the pass comes
                    due, so the one unbounded operation in the incremental
                    design never runs on the blocking hook path. Always returns
                    0; the deadline is stamped only if the pass completes.
                    """
                ),
    )
    qv.set_defaults(func=c.cmd_codex_quota_verify_internal)

def _build_stats_epoch_rebuild_parser(subparsers, name, *, help_text, xref=None):
    """Build the issue-#453 detached stats epoch worker parser."""
    c = _cctally()
    worker = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: converge a readable post-legacy
                    wrong-epoch stats index through the existing journal
                    resolver. Spawned by ordinary stats-backed commands so
                    whole-journal replay never lands on their blocking path.
                    Always returns 0; failures are logged and remain retryable.
                    """
                ),
    )
    worker.set_defaults(func=c.cmd_stats_epoch_rebuild_internal)

def _build_stats_corruption_heal_parser(subparsers, name, *, help_text, xref=None):
    """Build the #496 S3 detached stats corruption-heal worker parser."""
    c = _cctally()
    worker = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: rebuild a corrupt stats index from the
                    journal under its own maintenance-exclusive hold. Spawned by
                    the classifier-gated corruption heal so no statusline render
                    and no dashboard start blocks on the rebuild. Always returns
                    0; failures are logged and remain retryable.
                    """
                ),
    )
    worker.set_defaults(func=c.cmd_stats_corruption_heal_internal)

def _build_statusline_continue_parser(subparsers, name, *, help_text, xref=None):
    """Build the #825/#832 detached statusline continuation worker parser."""
    c = _cctally()
    worker = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: continue deferred statusline work
                    under the one reducer reservation it inherits, or (with
                    --wait) observe one blocking lock's release and post one
                    wake. Spawned by the event-driven continuation; never
                    polls. Always returns 0.
                    """
                ),
    )
    worker.add_argument("--reservation-fd", type=int, required=True,
                        help=argparse.SUPPRESS)
    worker.add_argument("--wait", default=None, help=argparse.SUPPRESS)
    worker.set_defaults(func=c.cmd_statusline_continue_internal)

def _build_artifact_retention_parser(subparsers, name, *, help_text, xref=None):
    """Build the #496 S6 detached retained-artifact reclamation worker parser."""
    c = _cctally()
    worker = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: reclaim retained corruption evidence
                    that the configured retention policy no longer keeps.
                    Scheduled at most once a day by an ordinary successful
                    command, and immediately whenever an interrupted sweep left
                    a plan to finish. Always returns 0; failures are logged and
                    remain retryable.
                    """
                ),
    )
    worker.set_defaults(func=c.cmd_artifact_retention_internal)

def _build_codex_replay_drain_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_codex-replay-drain` parser (public #5 §4)."""
    c = _cctally()
    rd = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached worker that performs the
                    byte-zero Codex replay a budgeted hook tick declined. The
                    replay is not sliceable, so the hook never attempts one and
                    a hook-only install would otherwise freeze all Codex ingest
                    permanently. Always returns 0; failures are written to
                    hook-tick.log.
                    """
                ),
    )
    rd.set_defaults(func=c.cmd_codex_replay_drain_internal)

def _build_bulk_pass_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_bulk-pass` parser (#1157 §3.3). `main` dispatches the
    child before any parsing; this entry keeps it in the command table."""
    bp = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: the dashboard's exiting child for one
                    corpus-scale pass. It requires the control pipe on stdin
                    and the result pipe its parent passes; without them it
                    exits 2.
                    """
                ),
    )
    bp.add_argument("--result-fd", type=int, default=None,
                    help=argparse.SUPPRESS)

    def _run(args):
        import _lib_bulk_pass
        argv = ([] if args.result_fd is None
                else ["--result-fd", str(args.result_fd)])
        return _lib_bulk_pass.child_main(argv)
    bp.set_defaults(func=_run)

def _build_codex_prune_drain_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_codex-prune-drain` parser (#968 spec 5.7)."""
    c = _cctally()
    pd = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached worker that drains recorded
                    Codex prune debt one source identity per transaction, off
                    the hook. Always returns 0; failures are written to
                    hook-tick.log.
                    """
                ),
    )
    pd.set_defaults(func=c.cmd_codex_prune_drain_internal)

def _build_quota_index_rebuild_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_quota-index-rebuild` parser (#977 C7)."""
    c = _cctally()
    qi = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached worker that rebuilds the
                    journal's Codex quota natural-key index off the hook,
                    with a bounded locked publication. Always returns 0;
                    the outcome is written to hook-tick.log.
                    """
                ),
    )
    qi.set_defaults(func=c.cmd_quota_index_rebuild_internal)

def _build_antigravity_quota_worker_parser(subparsers, name, *, help_text, xref=None):
    """Build the hidden `_antigravity-quota-worker` parser (#1145 S2 §6.4).
    `main` dispatches the worker before any parsing; this entry keeps it in
    the command table."""
    wp = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: the detached Antigravity quota worker
                    the agy status-line receiver wakes. It appends published
                    receipts to the journal, folds them into stats.db and
                    settles them, then exits.
                    """
                ),
    )
    wp.add_argument("--registration", required=True, help=argparse.SUPPRESS)

    def _run(args):
        import _cctally_antigravity_quota
        return _cctally_antigravity_quota.worker_main(
            ["--registration", args.registration])
    wp.set_defaults(func=_run)

def _build_codex_inventory_bootstrap_parser(subparsers, name, *, help_text, xref=None):
    """Build the `_codex-inventory-bootstrap` parser (#927 spec §4.2 B2)."""
    c = _cctally()
    ib = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: detached worker that backfills the
                    Codex retained-identity inventory off the hook, one
                    admitted chunk at a time. Always returns 0; the outcome
                    is written to hook-tick.log.
                    """
                ),
    )
    ib.set_defaults(func=c.cmd_codex_inventory_bootstrap_internal)

def _build_repair_symlinks_parser(subparsers, name, *, help_text, xref=None):
    """Build the `repair-symlinks` parser (registered via _REGISTRATION; #279 S6 W3).

    Move-only extraction of the former inline build_parser() block;
    call-time `c = _cctally()` binding, --help bytes unchanged.
    """
    c = _cctally()
    rs = subparsers.add_parser(
        name,
        help=help_text,
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
                    """\
                    Internal subcommand: additively create any missing
                    ~/.local/bin/ symlinks for cctally subcommands (issue #114).

                    Invoked best-effort by the npm postinstall on upgrade so new
                    cctally-* binaries become reachable without re-running
                    `cctally setup`. Gated to existing installs (>=1 symlink
                    already present); a fresh install is a silent no-op. Touches
                    only symlinks — no hooks, settings.json, or cache. Refuses
                    from a dev checkout.
                    """
                ),
    )
    rs.set_defaults(func=c.cmd_repair_symlinks)


class _Reg(NamedTuple):
    name: str
    builder: object
    help_text: object
    xref: object
    predicate: object


_REGISTRATION = (
    _Reg('sync-week', _build_sync_week_parser, "Compute weekly cost from session data and store in SQLite", None, None),
    _Reg('report', _build_report_parser, "Show current and trend dollars-per-1%% statistics", None, None),
    _Reg('forecast', _build_forecast_parser, "Project current-week usage to reset; show daily budgets", None, None),
    _Reg('budget', _build_budget_parser, "Budget for one provider, with pace and spend alerts", None, None),
    _Reg('percent-breakdown', _build_percent_breakdown_parser, "Show per-percent cost milestones for a week", None, None),
    _Reg('five-hour-breakdown', _build_five_hour_breakdown_parser, "Per-percent milestones inside one 5h block (mirror of percent-breakdown)", None, None),
    _Reg('tui', _build_tui_parser, "Live refreshing dashboard (current week, forecast, trend, sessions)", None, None),
    _Reg('dashboard', _build_dashboard_parser, "Launch the live web dashboard on http://localhost:8789", None, None),
    _Reg('record-usage', _build_record_usage_parser, "Record usage data from Claude Code status line", None, None),
    _Reg('record-credit', _build_record_credit_parser, "Record an in-place weekly credit the auto-detector misses", None, None),
    _Reg('refresh-usage', _build_refresh_usage_parser, "Force-fetch 7d/5h percent from OAuth API and record it", None, None),
    _Reg('cache-report', _build_cache_report_parser, "Show Claude cache diagnostics, Codex token reuse or Antigravity cache reads", None, None),
    _Reg('range-cost', _build_range_cost_parser, "Compute USD cost for a provider-aware time range", None, None),
    _Reg('blocks', _build_blocks_parser, "Show usage report grouped by 5-hour session blocks", "Alias of `cctally claude blocks` (the canonical form).", None),
    _Reg('statusline', _build_statusline_parser, "Compact one-line status for Claude Code hooks", "Alias of `cctally claude statusline` (the canonical form).", None),
    _Reg('five-hour-blocks', _build_five_hour_blocks_parser, "List API-anchored 5h blocks with rollup totals + 7d-drift columns", None, None),
    _Reg('cache-sync', _build_cache_sync_parser, "Sync (or rebuild) the session-entry cache", None, None),
    _Reg('daily', _build_daily_parser, "Show usage report grouped by date", "Alias of `cctally claude daily` (the canonical form).", None),
    _Reg('monthly', _build_monthly_parser, "Show usage report grouped by month", "Alias of `cctally claude monthly` (the canonical form).", None),
    _Reg('weekly', _build_weekly_parser, "Show usage grouped by subscription week (with Used %% and $/1%%)", "Alias of `cctally claude weekly` (the canonical form).", None),
    _Reg('codex-daily', _build_codex_daily_parser, "Show Codex usage report grouped by date (drop-in for `ccusage-codex daily`)", "Alias of `cctally codex daily` (the canonical form).", None),
    _Reg('codex-monthly', _build_codex_monthly_parser, "Show Codex usage grouped by month (drop-in for `ccusage-codex monthly`)", "Alias of `cctally codex monthly` (the canonical form).", None),
    _Reg('codex-weekly', _build_codex_weekly_parser, "Show Codex usage grouped by 7-day quota week", "Alias of `cctally codex weekly` (the canonical form).", None),
    _Reg('codex-session', _build_codex_session_parser, "Show Codex usage grouped by session (drop-in for `ccusage-codex session`)", "Alias of `cctally codex session` (the canonical form).", None),
    _Reg('project', _build_project_parser, "Roll Claude, Codex or Antigravity usage up by project", None, None),
    _Reg('diff', _build_diff_parser, "Compare usage of one or all providers between two windows", None, None),
    _Reg('session', _build_session_parser, "Show Claude usage grouped by sessionId (merges resumed-across-files sessions)", "Alias of `cctally claude session` (the canonical form).", None),
    _Reg('transcript', _build_transcript_parser, "Export or search conversation transcripts (anonymized export by default)", None, None),
    _Reg('claude', _build_claude_parser, "Claude-source reports (drop-in for `ccusage claude …`)", None, None),
    _Reg('codex', _build_codex_parser, "Codex-source reports (drop-in for `ccusage codex …`)", None, None),
    _Reg('antigravity', _build_antigravity_parser, "Antigravity-source reports (drop-in for `ccusage antigravity …`)", None, None),
    _Reg('config', _build_config_parser, "Get / set / unset persisted user preferences", None, None),
    _Reg('account', _build_account_parser, "Inspect per-provider account registry (list / show / label)", None, None),
    _Reg('telemetry', _build_telemetry_parser, "Show or change anonymous install-count telemetry", None, None),
    _Reg('alerts', _build_alerts_parser, "Manage threshold alerts", None, None),
    _Reg('setup', _build_setup_parser, "Install provider hooks/handlers + symlinks", None, None),
    _Reg('db', _build_db_parser, "Migration / DB management (status, skip, unskip)", None, None),
    _Reg('explain', _build_explain_parser, "Explain where locally retained usage went, ranked with evidence", None, None),
    _Reg('data-dir', _build_data_dir_parser, "Show or move the folder with cctally's data", None, None),
    _Reg('doctor', _build_doctor_parser, "Diagnose data freshness and install state", None, None),
    _Reg('dashboard-perf', _build_dashboard_perf_parser, "Read a running dashboard's tick cost; arm its phase trace", None, None),
    _Reg('pricing-check', _build_pricing_check_parser, "Detect stale or missing embedded model pricing", None, None),
    _Reg('quota', _build_quota_parser, "Report weekly quota consumption and metering-rate changes", None, None),
    _Reg('hook-tick', _build_hook_tick_parser, argparse.SUPPRESS, None, None),
    _Reg('__preview', _build_preview_parser, argparse.SUPPRESS, None, lambda c: getattr(c, "cmd_preview", None) is not None),
    _Reg('update', _build_update_parser, "Update cctally to the latest version", None, None),
    _Reg('_update-check', _build_update_check_parser, argparse.SUPPRESS, None, None),
    _Reg('_telemetry-beat', _build_telemetry_beat_parser, argparse.SUPPRESS, None, None),
    _Reg('_pricing-update', _build_pricing_update_parser, argparse.SUPPRESS, None, None),
    _Reg('_codex-quota-verify', _build_codex_quota_verify_parser, argparse.SUPPRESS, None, None),
    _Reg('_stats-epoch-rebuild', _build_stats_epoch_rebuild_parser, argparse.SUPPRESS, None, None),
    _Reg('_stats-corruption-heal', _build_stats_corruption_heal_parser, argparse.SUPPRESS, None, None),
    _Reg('_statusline-continue', _build_statusline_continue_parser, argparse.SUPPRESS, None, None),
    _Reg('_artifact-retention', _build_artifact_retention_parser, argparse.SUPPRESS, None, None),
    _Reg('_codex-replay-drain', _build_codex_replay_drain_parser, argparse.SUPPRESS, None, None),
    _Reg('_bulk-pass', _build_bulk_pass_parser, argparse.SUPPRESS, None, None),
    _Reg('_codex-prune-drain', _build_codex_prune_drain_parser, argparse.SUPPRESS, None, None),
    _Reg('_quota-index-rebuild', _build_quota_index_rebuild_parser, argparse.SUPPRESS, None, None),
    _Reg('_codex-inventory-bootstrap', _build_codex_inventory_bootstrap_parser, argparse.SUPPRESS, None, None),
    _Reg('_antigravity-quota-worker', _build_antigravity_quota_worker_parser, argparse.SUPPRESS, None, None),
    _Reg('repair-symlinks', _build_repair_symlinks_parser, argparse.SUPPRESS, None, None),
)


def build_parser() -> argparse.ArgumentParser:
    c = _cctally()
    providers = _provider_display_names()
    source_choices = ",".join(_analytics_source_choices())
    report_choices = ",".join(REPORT_SOURCES)
    quick_start_reports = "\n".join(
        f"  cctally report --source {source}"
        for source in _PHYSICAL_PROVIDER_SOURCES
    )
    p = argparse.ArgumentParser(
        prog="cctally",
        formatter_class=CLIHelpFormatter,
        description=textwrap.dedent(
            f"""\
            Track {providers} subscription usage and local USD cost in SQLite.

            Data flow:
              1) Claude Code hooks and status lines retain Claude usage and sessions.
              2) Native Codex handlers retain Codex sessions and quota windows.
              3) The agy status line or the App and IDE hooks retain Antigravity
                 quota; its calls are read from the local Antigravity stores.
              4) Provider-aware project, diff, range-cost, and cache-report commands
                 accept --source {{{source_choices}}}; report accepts
                 --source {{{report_choices}}}.
              5) Native reports keep {providers} quota percentages and
                 reset windows separate; `cctally <provider> quota` shows them.
            """
        ),
        epilog=(
            "Quick start:\n"
            "  cctally setup\n"
            f"{quick_start_reports}\n"
            "  cctally codex quota statusline"
        ),
    )
    p.add_argument(
        "-v", "--version",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Print cctally version (from CHANGELOG.md latest release header) and exit",
    )
    sub = p.add_subparsers(
        dest="command",
        required=False,
        title="commands",
        metavar="<command>",
    )

    for _reg in _REGISTRATION:
        if _reg.predicate is not None and not _reg.predicate(c):
            continue
        _reg.builder(sub, _reg.name, help_text=_reg.help_text, xref=_reg.xref)

    sub._choices_actions = [
        a for a in getattr(sub, "_choices_actions", [])
        if getattr(a, "help", None) is not argparse.SUPPRESS
    ]
    return p
