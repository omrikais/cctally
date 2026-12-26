"""Alert dispatch I/O + `cctally alerts test` entry point.

Lazy I/O sibling: holds the two helpers that perform real-world side
effects for the threshold-actions feature, plus the test-entry command:

- `_alerts_log_path()` — resolve / mkdir the `alerts.log` path under
  `LOG_DIR`. Pure path-derivation that touches the filesystem (creates
  the parent dir) on every call.
- `_dispatch_alert_notification(payload, *, popen_factory, mode, tz)` —
  spawn `osascript` (best-effort, non-blocking) to display a macOS
  Notification Center popup, then append a single tab-delimited line to
  `alerts.log` with the terminal status. Fire-and-forget contract; never
  raises.
- `cmd_alerts_test(args)` — synthetic-payload entry point exposed via
  `cctally alerts test`. Builds a payload through the same
  `_build_alert_payload_*` helpers production uses, routes through
  `_dispatch_alert_notification` with `mode="test"`, and reports the
  outcome via stdout / exit code.

The established pure payload primitives (`_alert_text_weekly`,
`_alert_text_five_hour`, `_escape_applescript_string`,
`_build_alert_payload_weekly`, `_build_alert_payload_five_hour`) live
in `bin/_lib_alerts_payload.py` (Phase A extraction); this module
imports them directly via `_load_lib`, which keeps the dispatch path
free of an extra bounce through cctally's re-exports. The S2 quota payload is
defined below beside its provider-neutral dispatch text because this stage does
not yet expose a dashboard payload consumer.

Kernel reads from `bin/_cctally_core` (call-time module-attribute access):
- `LOG_DIR` — base dir under which `alerts.log` lives. Promoted to
  `_cctally_core` 2026-05-22 (#84); test fixtures redirect via
  `monkeypatch.setattr(_cctally_core, "LOG_DIR", tmp)` (or the
  conftest `redirect_paths()` helper).
- `now_utc_iso` — single timestamp source used for both the log-line
  timestamp and the synthetic test payload's `crossed_at_utc`.

bin/cctally re-exports every public symbol below so the
`bin/cctally-alerts-dispatch-test` harness (SourceFileLoader-based,
attribute access via `m._dispatch_alert_notification(...)`) and the
existing internal call sites in `cmd_record_usage` + the dashboard
alerts/test handler resolve unchanged.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md
"""
from __future__ import annotations

import argparse
import contextvars
import datetime as dt
import os
import pathlib
import shutil
import subprocess
import sys

import _cctally_core


def _load_lib(name: str):
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    import importlib.util as _ilu
    p = pathlib.Path(__file__).resolve().parent / f"{name}.py"
    spec = _ilu.spec_from_file_location(name, p)
    mod = _ilu.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_lib_accounts = _load_lib("_lib_accounts")
_lib_alerts_payload = _load_lib("_lib_alerts_payload")
_alert_text_weekly = _lib_alerts_payload._alert_text_weekly
_alert_text_five_hour = _lib_alerts_payload._alert_text_five_hour
_alert_text_budget = _lib_alerts_payload._alert_text_budget
_alert_text_project_budget = _lib_alerts_payload._alert_text_project_budget
_alert_text_codex_budget = _lib_alerts_payload._alert_text_codex_budget
_alert_text_projected = _lib_alerts_payload._alert_text_projected
_escape_applescript_string = _lib_alerts_payload._escape_applescript_string
_with_next_step = _lib_alerts_payload._with_next_step
alert_next_step_line = _lib_alerts_payload.alert_next_step_line
_build_alert_payload_weekly = _lib_alerts_payload._build_alert_payload_weekly
_build_alert_payload_five_hour = _lib_alerts_payload._build_alert_payload_five_hour
_build_alert_payload_budget = _lib_alerts_payload._build_alert_payload_budget
_build_alert_payload_project_budget = _lib_alerts_payload._build_alert_payload_project_budget
_build_alert_payload_codex_budget = _lib_alerts_payload._build_alert_payload_codex_budget
_build_alert_payload_projected = _lib_alerts_payload._build_alert_payload_projected
synthetic_preview_week_start = _lib_alerts_payload.synthetic_preview_week_start


def _build_alert_payload_quota(
    *, source: str, source_root_key: str, logical_limit_key: str,
    observed_slot: str, window_minutes: int, resets_at_utc: str,
    threshold: int, kind: str, crossed_at_utc: str,
    qualifying_percent: float | None, projected_percent: float | None,
    account_key: str = _lib_accounts.UNATTRIBUTED,
) -> dict:
    """Build the provider-neutral durable quota alert payload. ``account_key``
    (#341) is the observation's account (per-account family)."""
    context = {
        "source": str(source), "source_root_key": str(source_root_key),
        "logical_limit_key": str(logical_limit_key), "observed_slot": str(observed_slot),
        "window_minutes": int(window_minutes), "resets_at_utc": str(resets_at_utc),
        "kind": str(kind),
        "qualifying_percent": (
            None if qualifying_percent is None else float(qualifying_percent)
        ),
        "projected_percent": (
            None if projected_percent is None else float(projected_percent)
        ),
    }
    return {
        "id": "quota:{source}:{root}:{limit}:{slot}:{minutes}:{reset}:{threshold}".format(
            source=source, root=source_root_key, limit=logical_limit_key,
            slot=observed_slot, minutes=int(window_minutes), reset=resets_at_utc,
            threshold=int(threshold),
        ),
        "axis": "quota", "threshold": int(threshold), "kind": str(kind),
        "crossed_at": crossed_at_utc, "alerted_at": crossed_at_utc,
        "account_key": str(account_key),
        **context, "context": context,
    }


def _alert_text_quota(payload: dict, _tz) -> tuple[str, str, str]:
    """Render provider-native quota wording without Claude-window aliases."""
    context = payload.get("context") or {}
    threshold = int(payload["threshold"])
    source = context.get("source") or payload.get("source") or "provider"
    if source == "antigravity":
        # #1145 S2 §6.12: the provider's own pool and window words; the
        # settlement precomputes the title and the breakdown command.
        title = str(context.get("title") or f"Antigravity quota {threshold}%")
        bucket = context.get("bucket_id") or context.get("observed_slot") or "quota"
        subtitle = f"{bucket} · reset {context.get('resets_at_utc')}"
        body = f"Actual usage {float(context.get('qualifying_percent') or 0):.0f}%"
        return title, subtitle, _with_next_step(body, payload, _tz)
    slot = context.get("observed_slot") or payload.get("observed_slot") or "quota"
    minutes = context.get("window_minutes") or payload.get("window_minutes")
    title = f"cctally - {source} quota {threshold}% reached"
    subtitle = f"{slot} · {minutes}m window" if minutes is not None else str(slot)
    kind = context.get("kind") or payload.get("kind") or "actual"
    if kind == "projected":
        body = f"Projected {float(context.get('projected_percent') or 0):.0f}% by reset"
    else:
        body = f"Actual usage {float(context.get('qualifying_percent') or 0):.0f}%"
    # Seventh axis, same affordance (#620 S1): quota is absent from the
    # dashboard alert envelope, so the CLI line is the only routing it gets.
    return title, subtitle, _with_next_step(body, payload, _tz)


def _build_alert_payload_antigravity_budget(
    *, threshold: int, crossed_at_utc: str, period_start_at: str, period: str,
    budget_usd: float, spent_usd: float, consumption_pct: float, coverage: str,
) -> dict:
    """#1145 S2 §6.12: the vendor-wide Antigravity budget crossing (axis
    ``antigravity_budget``). ``spent_usd`` is the priced lower bound that
    proved the threshold; ``coverage`` says whether it is complete."""
    context = {
        "period": str(period), "period_start_at": period_start_at,
        "budget_usd": float(budget_usd), "spent_usd": float(spent_usd),
        "consumption_pct": float(consumption_pct), "coverage": str(coverage),
        "alert_window_key": f"antigravity:budget@{period_start_at}",
    }
    return {
        "id": f"antigravity_budget:{_lib_accounts.VENDOR_WIDE}:{period_start_at}:"
              f"{int(threshold)}",
        "axis": "antigravity_budget", "provider": "antigravity",
        "threshold": int(threshold), "crossed_at": crossed_at_utc,
        "alerted_at": crossed_at_utc,  # set-then-dispatch
        "account_key": _lib_accounts.VENDOR_WIDE, "context": context,
    }


def _alert_text_antigravity_budget(payload: dict, tz) -> tuple[str, str, str]:
    """``Antigravity budget <n>%``; a partial-coverage amount is a lower
    bound and says so."""
    threshold = int(payload["threshold"])
    ctx = payload.get("context") or {}
    period_label = {"calendar-month": "this month", "calendar-week": "this week"}.get(
        ctx.get("period"), "this period")
    title = f"Antigravity budget {threshold}%"
    subtitle = f"{threshold}% of Antigravity budget ({period_label})"
    spent = float(ctx.get("spent_usd") or 0.0)
    budget = float(ctx.get("budget_usd") or 0.0)
    consumption = float(ctx.get("consumption_pct") or 0.0)
    bound = "≥ " if ctx.get("coverage") == "partial" else ""
    body = (f"Antigravity - {bound}${spent:,.2f} of ${budget:,.2f} "
            f"({consumption:.0f}% of budget)")
    return title, subtitle, _with_next_step(body, payload, tz)


def _alert_text_meter_rate_change(payload: dict, tz) -> tuple[str, str, str]:
    """#661 S2 §6.1: the non-threshold family's own copy.

    It states the direction and the size of the change, and it states them as
    a rate the provider sets rather than as anything cctally can act on. There
    is no threshold to name, which is the whole reason this family is not an
    `AXIS_REGISTRY` member.

    THREE deliberate divergences from the threshold builders, all recorded
    in `docs/alerts-gotchas.md` (#661 S2 Stage C review, F7b; the third
    added by #688):

    * The body does not end with `_with_next_step`. That helper derives its
      affordance through `alert_next_step_command`, which branches on
      `AXIS_REGISTRY` axes; this family is deliberately not one, so it has no
      window to scope and no branch to reach. The affordance is stated
      directly instead.
    * This builder and `_alert_text_quota` above it live in this glue module
      rather than in the pure `_lib_alerts_payload` kernel, which holds the
      other six. That is the placement both non-registry families use.
    * The BODY varies on a payload field, which no threshold builder does.
      #688 records a transition whenever the detector qualifies, including
      when the command's own verdict is withheld for a reason that bears on
      predicting forward, so a recorded transition may sit beside a verdict
      `cctally quota` refuses. Sending that user to a fitted budget that
      does not exist is a false instruction, so the body names the
      withholding instead and points at the evidence.

    NOT a fourth divergence (#697): the standard R8 `[<label>] ` title prefix
    is applied DOWNSTREAM by `_dispatch_alert_notification`, which resolves the
    account registry from this payload's own `provider` field rather than from
    `_AXIS_VENDOR`. The prefix is shared behaviour every axis takes, so this
    builder keeps its signature and its return and never learns about accounts.

    `effective_from` IS routed through `format_display_dt`. It is a clock
    instant, not a calendar day, so the carve-out `_alert_text_weekly`
    documents for `week_start_date` does not apply: slicing its first ten
    characters showed a user at UTC+13 or UTC-8 a date one day away from
    their own.
    """
    previous = float(payload.get("previous_units_per_point") or 0.0)
    new = float(payload.get("new_units_per_point") or 0.0)
    provider = str(payload.get("provider") or "claude").capitalize()
    if previous > 0.0 and new > 0.0:
        change = (new - previous) / previous * 100.0
        direction = "less" if change < 0 else "more"
        subtitle = (
            f"each meter point now covers {abs(change):.0f}% {direction} usage")
    else:
        subtitle = "the rate this account is metered at changed"
    raw = str(payload.get("effective_from") or "")
    try:
        effective = _lib_alerts_payload.format_display_dt(
            raw, tz, fmt="%Y-%m-%d", suffix=False) if raw else ""
    except ValueError:
        effective = ""
    withheld = payload.get("withholding_status")
    if withheld:
        tail = (f"The calibration was withheld ({withheld}), so no fitted "
                f"budget is available. Run `cctally quota` for the evidence.")
    else:
        tail = "Run `cctally quota` for the fitted budget and its evidence."
    body = f"Effective {effective}. {tail}" if effective else tail
    return f"cctally - {provider} metering rate changed", subtitle, body


# Phase B: severity policy + the cross-platform dispatch kernel. The kernel is
# pure (parameterized on platform + which_on_path); this module is the I/O glue
# that injects the real sys.platform / shutil.which and spawns with shell=False.
_lib_alert_axes = _load_lib("_lib_alert_axes")
severity_for = _lib_alert_axes.severity_for
_lib_alert_dispatch = _load_lib("_lib_alert_dispatch")
resolve_notifier = _lib_alert_dispatch.resolve_notifier
build_command = _lib_alert_dispatch.build_command
severity_to_urgency = _lib_alert_dispatch.severity_to_urgency


# `load_config` STAYS a shim that bounces through cctally's namespace (mirrors
# bin/_cctally_record.py): production monkeypatches `cctally.load_config`, and
# the dispatch tests patch this module-level name directly. Its natural home is
# _cctally_config; a direct import would silently bypass those patches.
def load_config(*args, **kwargs):
    return sys.modules["cctally"].load_config(*args, **kwargs)


# === Honest imports from extracted homes ===================================
# Spec 2026-05-17 §3.3: kernel symbols import from _cctally_core.
# LOG_DIR was promoted to _cctally_core 2026-05-22 (#84) and is read
# via call-time module-attribute access (this sibling no longer needs
# the historical _cctally() accessor).
from _cctally_core import now_utc_iso


# Axis -> the provider whose account registry drives the R8 `[label]` prefix.
# projected weekly_pct is Claude; its `*`-scoped vendor-budget metrics never take
# a prefix (account_key stays `*`), so mapping the whole axis to claude is safe.
_AXIS_VENDOR = {
    "weekly": "claude", "five_hour": "claude", "budget": "claude",
    "projected": "claude", "project_budget": "claude",
    "codex_budget": "codex", "quota": "codex",
}


def _alert_label_prefix(axis: str, account_key: "str | None",
                        provider: "object | None" = None) -> str:
    """Return ``"[<label>] "`` for an account-specific crossing when the vendor
    has >1 real account (R8), else ``""``. Best-effort + never-raise: a missing
    DB / read error / vendor-wide (`*`) row yields no prefix, so a ≤1-real-account
    install's alert text stays byte-identical to today.

    Delegates the R8 gate + label precedence to the single-definition helpers
    ``_cctally_account.provider_is_decorated`` / ``account_label`` (P2-CQ1) so
    the ">1 real account" trigger and the key->label map have exactly one home;
    this wrapper only opens the RO connection and stays best-effort/never-raise.

    #702: the gate is the canonical predicate itself, negated at the call site.
    This site previously inverted the underlying counter by hand
    (``real_account_count(conn, vendor) <= 1``), which is a second written form
    of the R8 threshold — the arrangement that lets the two spellings disagree
    if the threshold ever moves. ``provider_is_decorated`` is ``> 1``, so the
    suppressed branch is ``not provider_is_decorated(...)``.

    #697: the VENDOR comes from the payload's own ``provider`` when it carries
    one, and from ``_AXIS_VENDOR`` otherwise. The metering-rate-change family
    is the only payload that carries the key, and it is authoritative there —
    the family's visible title is derived from that same field, so a static map
    entry could send a Codex title to Claude's registry with nothing reporting
    the disagreement. The lookup is normalized because ``real_account_count``
    matches ``accounts.provider`` exactly, and an unmatched provider degrades
    silently to no prefix. The whole resolution sits INSIDE the guard so that a
    provider whose ``__str__`` raises cannot escape the never-raise contract.
    """
    if not account_key or account_key == _lib_accounts.VENDOR_WIDE:
        return ""
    try:
        vendor = str(provider).strip().lower() if provider is not None else ""
        if not vendor:
            vendor = _AXIS_VENDOR.get(axis)
        if vendor is None:
            return ""
        import sqlite3 as _sq
        import _cctally_account
        db_path = _cctally_core.DB_PATH
        if not db_path.exists():
            return ""
        # #787 / #861: each statement is one stats query session, read with
        # the policy `alerts test`'s startup phase chose (item 6, AD2); on
        # the dispatch path the writer's own open established the store.
        # The enclosing `except Exception` degrades the label, never the
        # alert.
        import _cctally_store_access as _store_access
        conn = _store_access.statement_reader(
            "stats", startup=False,
            policy=_STATS_READ_POLICY.get())
        try:
            if not _cctally_account.provider_is_decorated(conn, vendor):
                return ""
            # #416 §6: population-aware, so two accounts that auto-label to
            # one email do not print the same alert prefix.
            return f"[{_cctally_account.display_account_label(conn, account_key)}] "
        finally:
            conn.close()
    except Exception:
        return ""


def _alerts_log_path() -> "pathlib.Path":
    """Return ``~/.local/share/cctally/logs/alerts.log`` (parent dirs created).

    Reads ``LOG_DIR`` from ``_cctally_core`` at call time. Tests patch via
    ``monkeypatch.setattr(_cctally_core, "LOG_DIR", tmp)`` (or the
    conftest ``redirect_paths()`` helper).
    """
    log_dir = _cctally_core.LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "alerts.log"


def _dispatch_alert_notification(
    payload: dict,
    *,
    popen_factory=subprocess.Popen,
    mode: str = "real",
    tz: "object | None" = None,
    platform: "str | None" = None,
    which_on_path=None,
) -> str:
    """Dispatch a notification for a crossed threshold (non-blocking, best-effort).

    Picks the active notifier (osascript / notify-send / a config-driven
    command_template / none) via the pure ``_lib_alert_dispatch`` kernel, builds
    its exact arg-list, and spawns it with ``shell=False``. Returns one of:
      ``"queued"``                  Popen succeeded
      ``"no_notifier:none"``        auto/none resolved to no popup on this host
      ``"no_notifier:unavailable"`` an explicit osascript/notify-send is missing
      ``"spawn_error: <ExcType>: <msg>"`` Popen raised
    Writes EXACTLY ONE line to ``alerts.log`` with the terminal status PLUS the
    crossing's 3-tier severity as a trailing column. Never raises: the config
    read, Popen-spawn failures, and log-write failures are all swallowed so the
    dispatch contract stays independent of the OS / FS / user-config state.

    ``platform`` (sys.platform-style) and ``which_on_path`` (name -> bool) are
    injectable so every OS branch + the no-notifier paths are testable from any
    host; both default to the real ``sys.platform`` / ``shutil.which``.

    Production callers ignore the return value (fire-and-forget); test
    callers assert on it via an injected ``popen_factory``.

    Integration-harness escape hatch: when ``popen_factory`` is left as
    its default (``subprocess.Popen``) AND the env var
    ``CCTALLY_TEST_POPEN_FACTORY=raise_filenotfound`` is set, swap in a
    factory that raises ``FileNotFoundError("no osascript")``. Used by
    ``bin/cctally-alerts-test`` to exercise the spawn-error branch
    end-to-end (subprocess invocation of ``cctally record-usage`` —
    direct kwargs-injection isn't reachable through the CLI). Only the
    one canonical token is honored; unknown values fall through to real
    Popen so a typo can't silently neuter dispatch in production.
    """
    if (
        popen_factory is subprocess.Popen
        and os.environ.get("CCTALLY_TEST_POPEN_FACTORY") == "raise_filenotfound"
    ):
        def _raise_filenotfound(*_args, **_kwargs):
            raise FileNotFoundError("no osascript")
        popen_factory = _raise_filenotfound

    axis = payload["axis"]
    if axis == "weekly":
        title, subtitle, body = _alert_text_weekly(payload, tz)
    elif axis == "five_hour":
        title, subtitle, body = _alert_text_five_hour(payload, tz)
    elif axis == "budget":
        title, subtitle, body = _alert_text_budget(payload, tz)
    elif axis == "project_budget":
        title, subtitle, body = _alert_text_project_budget(payload, tz)
    elif axis == "codex_budget":
        title, subtitle, body = _alert_text_codex_budget(payload, tz)
    elif axis == "projected":
        title, subtitle, body = _alert_text_projected(payload, tz)
    elif axis == "quota":
        title, subtitle, body = _alert_text_quota(payload, tz)
    elif axis == "antigravity_budget":
        title, subtitle, body = _alert_text_antigravity_budget(payload, tz)
    elif axis == "meter_rate_change":
        title, subtitle, body = _alert_text_meter_rate_change(payload, tz)
    else:
        title, subtitle, body = (
            "cctally - alert",
            "",
            f"axis={axis} threshold={payload.get('threshold')}",
        )

    # R8 label prefix (#341): an account-specific crossing gains a `[<label>] `
    # title prefix ONLY when the vendor has >1 real account. Byte-identical at
    # <=1 real account (empty prefix). Applied to the notification title only.
    # #697: the vendor whose registry is counted comes from the payload's own
    # `provider` when it carries one, and from `_AXIS_VENDOR` otherwise.
    account_key = payload.get("account_key")
    title = _alert_label_prefix(axis, account_key, payload.get("provider")) + title

    # Severity (3-tier) drives both the notify-send urgency token and the
    # trailing log column. A missing threshold (defensive — shouldn't happen for
    # a real crossing) floors at "info".
    threshold = payload.get("threshold")
    if axis == "meter_rate_change":
        # #661 S2 §6.1: this family carries an EXPLICIT severity, because a
        # rate transition has no percentage threshold for `severity_for` to
        # map. Reading it verbatim is what keeps the three tiers meaningful
        # here; falling through would floor every transition at `info`.
        #
        # #750 S2: the vocabulary is RESOLVED from the kernel's own tuple
        # rather than restated as a literal. A restated literal makes this the
        # second written form of the same rule, which is exactly the
        # arrangement #747 closed on the envelope: a fourth member added to
        # `RATE_CHANGE_SEVERITIES`, to the TypeScript tuple and to the CSS
        # passes every parity test and is still clamped to `info` here, so the
        # OS notification's urgency and the trailing `alerts.log` column are
        # wrong while the suite is green.
        #
        # Guarded the same way `_cctally_dashboard_envelope` guards its copy,
        # and an unresolvable kernel degrades to NO clamp. This function's
        # contract is that it never raises, and clamping against an empty
        # vocabulary would send every correct severity to `info`.
        severity = str(payload.get("severity") or "info")
        try:
            _severities = frozenset(
                _load_lib("_lib_meter_rate_change").RATE_CHANGE_SEVERITIES)
        except Exception:                              # noqa: BLE001
            _severities = None
        if _severities is not None and severity not in _severities:
            severity = "info"
    else:
        try:
            severity = severity_for(int(threshold)) if threshold is not None else "info"
        except (TypeError, ValueError):
            severity = "info"
    urgency = severity_to_urgency(severity)

    if platform is None:
        platform = sys.platform
    if which_on_path is None:
        which_on_path = lambda name: shutil.which(name) is not None

    # Guarded so a malformed user config (or a load_config raise) never breaks
    # the never-raise contract: fall back to auto-detect / no custom command.
    try:
        alerts_cfg = _cctally_core._get_alerts_config(load_config())
    except Exception:
        alerts_cfg = {"notifier": "auto", "command_template": None}

    notifier = resolve_notifier(
        alerts_cfg, platform=platform, which_on_path=which_on_path
    )
    args = build_command(
        notifier,
        title=title,
        subtitle=subtitle,
        body=body,
        severity=severity,
        urgency=urgency,
        payload=payload,
        command_template=alerts_cfg.get("command_template"),
    )

    status: str
    if args is None:
        # 'none' (auto resolved to no popup, or notifier='none') vs an
        # explicitly-selected native backend that is unavailable on this host.
        selector = alerts_cfg.get("notifier", "auto")
        reason = "unavailable" if selector in ("osascript", "notify-send") else "none"
        status = f"no_notifier:{reason}"
    else:
        if os.environ.get("CCTALLY_ACCEPTANCE_PROCESS_LOG"):
            # #1145 S2 §11.2: acceptance-only record of the notifier argv.
            import _lib_antigravity_paths
            _lib_antigravity_paths.acceptance_process_log("notifier", args)
        try:
            popen_factory(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            status = "queued"
        except (FileNotFoundError, PermissionError, OSError) as exc:
            status = f"spawn_error: {exc.__class__.__name__}: {exc}"

    # SINGLE log line per dispatch attempt (Codex P1#2 fix: no contradictory
    # "queued" + "spawn_error" pair). Severity is appended as the 7th column.
    try:
        log_path = _alerts_log_path()
        ctx = payload.get("context") or {}
        window_key = (
            # #1145 S2 §6.12: `antigravity:<bucket>@<anchor>` and
            # `antigravity:budget@<period_start>`; legacy payloads carry no
            # such key, so their lines stay byte-identical.
            ctx.get("alert_window_key")
            or ctx.get("week_start_date")
            or ctx.get("five_hour_window_key")
            or ctx.get("week_start_at")
            or ctx.get("period_start_at")
            or ""
        )
        # 8th tab field (#341, spec §6): the account_key the crossing wrote
        # under (`*` for vendor-wide rows). UNCONDITIONAL — the log is runtime
        # state, exempt from the R8 byte-stability contract.
        log_account_key = account_key or _lib_accounts.VENDOR_WIDE
        line = (
            f"{now_utc_iso()}\t{axis}\t{payload.get('threshold')}\t{window_key}"
            f"\t{mode}\t{status}\t{severity}\t{log_account_key}\n"
        )
        with open(log_path, "a") as f:
            f.write(line)
    except OSError:
        pass  # log-write failures must not affect dispatch contract

    return status


def _synthetic_instant_days_ago(days: int) -> str:
    """A timezone-aware ISO instant `days` before now (#699).

    Negative goes forward, which is what a quota reset needs. Both non-registry
    synthetics require real instants rather than placeholders: the rate-change
    body renders an effective date, and the quota body renders a reset.
    """
    moment = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    return moment.isoformat().replace("+00:00", "Z")


def _test_alert_account_key(vendor: str) -> str:
    """A REAL account key for `vendor`, else the vendor-wide sentinel (#699).

    This is what makes the R8 `[<label>]` prefix observable from
    `alerts test`: on a decorated install the synthetic carries a key the
    registry can label, and on a single-account install it falls back to `*`,
    which `_alert_label_prefix` suppresses — so that install's output stays
    byte-identical, exactly as R8 requires.

    Best-effort and never-raise, following `_alert_label_prefix`: a missing
    database, an unreadable registry or an empty one all degrade to the
    sentinel rather than turning a rehearsal into an error path.
    """
    try:
        import sqlite3 as _sq
        import _cctally_account
        import _cctally_store
        db_path = _cctally_core.DB_PATH
        if not db_path.exists():
            return _lib_accounts.VENDOR_WIDE
        # #787 / #861: per-statement stats query sessions, read with the
        # policy `alerts test`'s startup phase chose (item 6, AD2).
        import _cctally_store_access as _store_access
        conn = _store_access.statement_reader(
            "stats", startup=False,
            policy=_STATS_READ_POLICY.get())
        try:
            for row in _cctally_account.load_accounts(conn, vendor):
                key = str(row.get("account_key") or "")
                if key and key not in (_lib_accounts.UNATTRIBUTED,
                                       _lib_accounts.VENDOR_WIDE):
                    return key
        finally:
            conn.close()
    except Exception:                                  # noqa: BLE001
        return _lib_accounts.VENDOR_WIDE
    return _lib_accounts.VENDOR_WIDE


#: The stats read policy of `alerts test`'s startup phase (#787 / #861
#: item 6): `_cctally_store_access.reader_startup` converts or recovers a
#: store the base's guarded open read through, and names the diagnostic
#: policy for a schema-behind store. Unset (None) on the alert-dispatch
#: path, whose recording writer has already opened stats as owner, so a
#: detector never reaches an owner open through an alert label.
_STATS_READ_POLICY: "contextvars.ContextVar[str | None]" = (
    contextvars.ContextVar("alerts_stats_read_policy", default=None))


def cmd_alerts_test(args: argparse.Namespace) -> int:
    """`cctally alerts test`: its stats startup phase, then the rehearsal."""
    policy = None
    if _cctally_core.DB_PATH.exists():
        import _cctally_store_access as _store_access
        try:
            policy = _store_access.reader_startup("stats")
        except Exception:  # noqa: BLE001 — the readers degrade on their own
            policy = None
    token = _STATS_READ_POLICY.set(policy)
    try:
        return _cmd_alerts_test(args)
    finally:
        _STATS_READ_POLICY.reset(token)


def _cmd_alerts_test(args: argparse.Namespace) -> int:
    """Send a synthetic test alert through the dispatch pipeline.

    Builds a synthetic payload via the same ``_build_alert_payload_*``
    helpers production uses, then routes through ``_dispatch_alert_notification``
    with ``mode="test"`` so the alerts.log line carries the ``test``
    discriminator (5th tab-delimited field) — distinguishes from real
    threshold-crossing alerts written by ``cmd_record_usage``.

    No DB writes: this path exists purely to validate end-to-end
    osascript + log behavior. Exit codes:
      0  alert was queued (Popen succeeded)
      1  osascript missing on this host (FileNotFoundError)
      2  --threshold out of [1, 100] range
      3  other spawn error (PermissionError, OSError, ...)
    """
    if args.axis == "weekly":
        axis = "weekly"
    elif args.axis == "budget":
        axis = "budget"
    elif args.axis == "project-budget":
        axis = "project_budget"
    elif args.axis == "codex-budget":
        axis = "codex_budget"
    elif args.axis == "projected":
        axis = "projected"
    elif args.axis == "quota":
        axis = "quota"
    elif args.axis == "meter-rate-change":
        axis = "meter_rate_change"
    elif args.axis == "antigravity-quota":
        axis = "antigravity_quota"
    elif args.axis == "antigravity-budget":
        axis = "antigravity_budget"
    else:
        axis = "five_hour"
    # #699: `--threshold` now defaults to None so that "supplied" is
    # distinguishable from "defaulted". Every axis that takes one still gets 90
    # when it is omitted, which keeps the existing surface byte-identical.
    raw_threshold = getattr(args, "threshold", None)
    if axis == "meter_rate_change" and raw_threshold is not None:
        # Exit 2 is native-usage per docs/cli-contract.md. The message names
        # BOTH the axis and the flag: a refusal that does not say what failed
        # costs the reader more than one that gives no reason at all.
        print(
            "cctally: --axis meter-rate-change does not accept --threshold; "
            "a metering-rate change has no percentage threshold and carries "
            "an explicit severity instead",
            file=sys.stderr,
        )
        return 2
    threshold = 90 if raw_threshold is None else int(raw_threshold)
    # --threshold range stays [1, 100] (F5): the cap is axis-uniform with the
    # existing weekly/5h thresholds. Over-budget tiers (>100%) are a v2
    # deferral, not an oversight — see spec §2 (F5).
    if not (1 <= threshold <= 100):
        print(
            f"cctally: --threshold must be in [1, 100], got {threshold}",
            file=sys.stderr,
        )
        return 2
    if axis == "weekly":
        # The preview must carry the reset INSTANT a real crossing carries;
        # without it the body renders the day-granularity fallback a
        # pre-column historical row degrades to, which is not what this
        # command exists to show.
        preview_week_start = synthetic_preview_week_start()
        payload = _build_alert_payload_weekly(
            threshold=threshold,
            crossed_at_utc=now_utc_iso(),
            week_start_date=preview_week_start.date().isoformat(),
            week_start_at=preview_week_start.isoformat().replace("+00:00", "Z"),
            cumulative_cost_usd=1.23,
            dollars_per_percent=0.01,
        )
    elif axis == "budget":
        # Synthetic budget payload — NO DB writes (test/real divergence
        # contract). spent scaled to the threshold so the body line reads
        # plausibly (e.g. 100% → $300 of $300).
        payload = _build_alert_payload_budget(
            threshold=threshold,
            crossed_at_utc=now_utc_iso(),
            week_start_at=dt.date.today().isoformat(),
            budget_usd=300.0,
            spent_usd=300.0 * threshold / 100.0,
            consumption_pct=float(threshold),
        )
    elif axis == "project_budget":
        # Synthetic per-project budget payload — NO DB writes (test/real
        # divergence contract), NO real budget.projects entry required. A small
        # $25 budget at $26 spent (104%) reads plausibly regardless of the
        # --threshold (the body line shows the at-crossing snapshot the dashboard
        # would render).
        payload = _build_alert_payload_project_budget(
            threshold=threshold,
            crossed_at_utc=now_utc_iso(),
            week_start_at=dt.date.today().isoformat(),
            project="example-project",
            project_key="/example/repos/example-project",
            budget_usd=25.0,
            spent_usd=26.0,
            consumption_pct=104.0,
        )
    elif axis == "codex_budget":
        # Synthetic Codex budget payload — NO DB writes (test/real divergence
        # contract), NO real budget.codex entry required. A $200 calendar-month
        # budget reads plausibly; spent scaled to the threshold so the body line
        # reads as the at-crossing snapshot the dashboard would render.
        payload = _build_alert_payload_codex_budget(
            threshold=threshold,
            crossed_at_utc=now_utc_iso(),
            period_start_at=dt.date.today().replace(day=1).isoformat(),
            period="calendar-month",
            budget_usd=200.0,
            spent_usd=200.0 * threshold / 100.0,
            consumption_pct=float(threshold),
        )
    elif axis == "projected":
        # Synthetic projected-pace payload — NO DB writes (test/real divergence
        # contract). The metric discriminator picks the wiring; projected_value
        # is the threshold's denominator-relative value (so the body reads
        # plausibly, e.g. weekly 100% → "~100% of cap", budget 100% → "$300 of
        # $300"). denominator is the at-crossing target the row would carry
        # (Codex P0-4): 100.0 for weekly_pct, $300 for budget_usd, $200 for
        # codex_budget_usd (matching the codex_budget axis test-alert budget).
        metric = getattr(args, "metric", "weekly_pct")
        if metric == "budget_usd":
            denominator = 300.0
            projected_value = 300.0 * threshold / 100.0
        elif metric == "codex_budget_usd":
            denominator = 200.0
            projected_value = 200.0 * threshold / 100.0
        else:  # weekly_pct
            denominator = 100.0
            projected_value = float(threshold)
        payload = _build_alert_payload_projected(
            metric=metric,
            threshold=threshold,
            projected_value=projected_value,
            denominator=denominator,
            week_start_at=dt.date.today().isoformat(),
        )
    elif axis == "meter_rate_change":
        # #699: the family is deliberately NOT in `AXIS_REGISTRY`, so there is
        # no `_build_alert_payload_*` helper for it. The synthetic descriptor
        # is built HERE and passed through the real
        # `_lib_meter_rate_change.alert_payload`, which is what keeps that
        # kernel clock-, database- and policy-free while still rehearsing the
        # exact payload production dispatches.
        import _lib_meter_rate_change as _mrc
        previous, new = 2_442_620.0, 1_665_096.0
        effective = _synthetic_instant_days_ago(7)
        payload = _mrc.alert_payload(_mrc.RateChangeTransition(
            provider="claude",
            account_key=_test_alert_account_key("claude"),
            effective_from=effective,
            previous_units_per_point=previous,
            new_units_per_point=new,
            # Computed by the real kernel rather than hardcoded, so a change
            # to the severity boundaries is rehearsed here too. These rates
            # are a 31.8% drop — the maintainer's own observed transition —
            # which lands on `alarm`.
            severity=_mrc.transition_severity(previous, new),
            detected_at=now_utc_iso(),
            # The #690 disclosure, so the rehearsal exercises the withheld
            # copy rather than only the ordinary path.
            withholding_status="unsupported-model-mix",
            detector_input_causes='["unsupported-composition"]',
            composition_provenance='["forecast-aggregate"]',
            baseline_withheld_days=3,
        ))
    elif axis == "quota":
        # #699: also outside `AXIS_REGISTRY`, but this one HAS a payload
        # builder, so the synthetic goes through it unchanged. `source` is
        # `codex` because that is the only vendor this family observes, and
        # `_AXIS_VENDOR` maps the axis to the same vendor for the R8 lookup.
        payload = _build_alert_payload_quota(
            source="codex",
            source_root_key="default",
            logical_limit_key="weekly",
            observed_slot=_synthetic_instant_days_ago(2),
            window_minutes=10080,
            resets_at_utc=_synthetic_instant_days_ago(-5),
            threshold=threshold,
            kind="weekly",
            crossed_at_utc=now_utc_iso(),
            qualifying_percent=float(threshold),
            projected_percent=min(100.0, float(threshold) + 5.0),
            account_key=_test_alert_account_key("codex"),
        )
    elif axis == "antigravity_quota":
        # #1145 S2 §6.12: the synthetic goes through the settlement's own
        # payload builder, so the rehearsal carries the real title, provider,
        # window key and next-command shape. NO DB writes.
        import _cctally_antigravity_quota as _agq
        anchor = dt.datetime.now(dt.timezone.utc).replace(
            minute=0, second=0, microsecond=0) + dt.timedelta(hours=3)
        payload = _agq.antigravity_quota_alert_payload(
            profile_key="0" * 16, account_key=_lib_accounts.UNATTRIBUTED,
            bucket_id="gemini-5h", anchor=anchor, threshold=threshold,
            used_percent=float(threshold),
            next_command=("cctally antigravity quota breakdown --bucket gemini-5h "
                          f"--reset-at {anchor:%Y-%m-%dT%H:%M:%SZ}"),
            now=dt.datetime.now(dt.timezone.utc))
        axis = "quota"
    elif axis == "antigravity_budget":
        # A $50 calendar-month Antigravity budget, spent scaled to the
        # threshold; NO DB writes, NO real budget.antigravity required.
        today = dt.datetime.now(dt.timezone.utc)
        payload = _build_alert_payload_antigravity_budget(
            threshold=threshold, crossed_at_utc=now_utc_iso(),
            period_start_at=today.replace(day=1, hour=0, minute=0, second=0,
                                          microsecond=0).isoformat(timespec="seconds"),
            period="calendar-month", budget_usd=50.0,
            spent_usd=50.0 * threshold / 100.0, consumption_pct=float(threshold),
            coverage="complete")
    else:
        payload = _build_alert_payload_five_hour(
            threshold=threshold,
            crossed_at_utc=now_utc_iso(),
            five_hour_window_key=int(dt.datetime.now(dt.timezone.utc).timestamp()),
            block_start_at=now_utc_iso(),
            block_cost_usd=1.23,
            primary_model="claude-sonnet-4-6",
        )
    # Resolve and report the active notifier for display BEFORE dispatch — the
    # config read is guarded the same way `_dispatch_alert_notification` guards
    # its own (so a malformed config never crashes `alerts test`). This is
    # purely informational; the dispatch path re-resolves independently.
    try:
        alerts_cfg = _cctally_core._get_alerts_config(load_config())
    except Exception:
        alerts_cfg = {"notifier": "auto", "command_template": None}
    notifier = resolve_notifier(
        alerts_cfg,
        platform=sys.platform,
        which_on_path=lambda name: shutil.which(name) is not None,
    )
    print(f"notifier: {notifier}")
    status = _dispatch_alert_notification(payload, mode="test")
    if status == "queued":
        print("Test alert dispatched (mode=test). Check Notification Center.")
        return 0
    if "FileNotFoundError" in status:
        print(f"cctally: {status}", file=sys.stderr)
        return 1
    print(f"cctally: {status}", file=sys.stderr)
    return 3
