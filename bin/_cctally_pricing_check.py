"""`cctally pricing-check` subcommand entry point.

I/O sibling: holds the network/existence fetchers + `cmd_pricing_check`
+ the text renderer + `_pricing_observed_models` (the offline cache-scan
coverage leg, #125 Batch E C7), plus the two `_ENV_PRICING_*`
test-injection env-var name constants (module-private here). The pure
decision kernel lives in `_lib_pricing_check` (imported qualified,
module-top).

Honest *name* imports are KERNEL-ONLY (`_cctally_core`). The qualified
`_lib_pricing_check` import is the eagerly-preloaded library kernel
(bin/cctally:287). Every other sibling-homed symbol the command calls is
reached via the call-time `_cctally()` accessor so test monkeypatches
through `cctally`'s namespace are preserved — see spec §3.2.

bin/cctally re-exports `cmd_pricing_check` (eager) so the parser's
`set_defaults(func=c.cmd_pricing_check)` resolves unchanged.

Spec: docs/superpowers/specs/2026-05-30-extract-diagnostics-cmd-design.md
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys
import urllib.request

import _cctally_core
import _lib_pricing_check
from _cctally_core import _command_as_of, eprint


def _cctally():
    """Resolve the current `cctally` module at call-time (spec §3.2)."""
    return sys.modules["cctally"]


# ── pricing-check network legs (spec §5.2) ──────────────────────────────
#
# Hidden dev hooks (like `project`'s CCTALLY_AS_OF): read at call time, NOT
# import time, so a test/harness can set them in the child process env. They
# are deliberately absent from `--help` — they only exist to make the
# network legs deterministic in tests (invariant #4: no test hits the
# network). When set to a path, the corresponding fetcher reads that local
# JSON instead of issuing an HTTP request.
_ENV_PRICING_LITELLM_FILE = "CCTALLY_PRICING_LITELLM_FILE"
_ENV_PRICING_MODELS_FILE = "CCTALLY_PRICING_MODELS_FILE"


def _fetch_litellm_prices() -> "tuple[dict, bool]":
    """Fetch the LiteLLM model_prices map. Returns ``(data, ok)``.

    NEVER raises to the caller: on any failure (bad inject file, network
    error, non-JSON, non-dict body) returns ``({}, False)`` so the drift
    leg degrades gracefully (spec invariant #1). Honors the hidden
    ``CCTALLY_PRICING_LITELLM_FILE`` env hook for deterministic tests.
    """
    c = _cctally()
    inject = os.environ.get(_ENV_PRICING_LITELLM_FILE, "").strip()
    if inject:
        try:
            data = json.loads(pathlib.Path(inject).read_text())
            return (data, True) if isinstance(data, dict) else ({}, False)
        except Exception:
            return {}, False
    try:
        # UA can be plain here — LiteLLM is a raw GitHub JSON blob, not the
        # Anthropic rate-limited surface that requires `claude-code/*`.
        req = urllib.request.Request(
            c.LITELLM_PRICES_URL, headers={"User-Agent": "cctally"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (data, True) if isinstance(data, dict) else ({}, False)
    except Exception as exc:
        eprint(f"[pricing-check] LiteLLM fetch failed: {exc}")
        return {}, False


def _fetch_anthropic_models_or_none() -> "dict | None":
    """GET https://api.anthropic.com/v1/models with the Claude OAuth bearer.

    Returns the parsed JSON object on success, or ``None`` on ANY failure
    (no token, 401/403, network error, non-JSON, non-dict body) so the
    existence leg degrades to ``status: degraded``. NEVER raises to the
    caller — wrapped in a broad try/except.

    C0 DE-RISK SPIKE STATUS — UNVERIFIED LIVE REACHABILITY: this code path
    was authored WITHOUT a live `/v1/models` call (the sandbox has no real
    OAuth token). It is UNKNOWN whether the Claude Code OAuth bearer
    authorizes `GET /v1/models`; if the endpoint 401/403s, this function
    returns None and the existence leg reports `status: degraded` (the
    feature still stands on LiteLLM drift + the local coverage guard). The
    maintainer must run `cctally pricing-check` on a machine with a real
    OAuth token to confirm the leg actually reaches `status: ok`. The whole
    leg is fully exercisable offline via `CCTALLY_PRICING_MODELS_FILE`.
    """
    c = _cctally()
    try:
        token = c._resolve_oauth_token()
        if not token:
            return None
        # Mirror the OAuth-usage UA discipline: Anthropic rate-limits
        # per-UA, so use `claude-code/<version>` (NOT Python-urllib).
        # RAW config read (NOT load_config / _load_config_unlocked — both
        # call ensure_dirs() and would mutate a fresh HOME, violating the
        # read-only contract). Honors an `oauth_usage.user_agent` override
        # when config.json exists; otherwise the default `claude-code/<v>`.
        raw_cfg = {}
        try:
            if _cctally_core.CONFIG_PATH.exists():
                parsed = json.loads(
                    _cctally_core.CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    raw_cfg = parsed
        except (json.JSONDecodeError, OSError):
            raw_cfg = {}
        cfg = c._get_oauth_usage_config(raw_cfg)
        user_agent = c._resolve_oauth_usage_user_agent(cfg)
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/models",
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "anthropic-version": "2023-06-01",
                "User-Agent": user_agent,
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        eprint(f"[pricing-check] /v1/models fetch failed: {exc}")
        return None


def _pricing_existence_check() -> dict:
    """Anthropic-only vendor `/v1/models` coverage gap.

    Returns ``{"status": "ok"|"degraded"|"skipped", "unpriced_vendor_models":
    [...]}``. ``ok`` = the vendor list was obtained; the gap is the IDs the
    vendor offers that ``_resolve_model_pricing`` cannot price. ``degraded``
    = the fetch failed (no token / 401 / network / non-JSON). Honors the
    hidden ``CCTALLY_PRICING_MODELS_FILE`` env hook.

    Codex existence is intentionally out of scope (no OpenAI credentials —
    spec §4 non-goals); the payload's existence block is Anthropic-only.
    """
    c = _cctally()
    inject = os.environ.get(_ENV_PRICING_MODELS_FILE, "").strip()
    if inject:
        try:
            raw = json.loads(pathlib.Path(inject).read_text())
        except Exception:
            return {"status": "degraded", "unpriced_vendor_models": []}
    else:
        raw = _fetch_anthropic_models_or_none()
        if raw is None:
            return {"status": "degraded", "unpriced_vendor_models": []}
    if not isinstance(raw, dict):
        return {"status": "degraded", "unpriced_vendor_models": []}
    ids = [m.get("id") for m in raw.get("data", []) if isinstance(m, dict) and m.get("id")]
    # Detection-only: warn=False so a vendor model we don't price doesn't
    # fire the cost-engine's one-shot stderr warning.
    gap = sorted(i for i in ids if c._resolve_model_pricing(i, warn=False) is None)
    return {"status": "ok", "unpriced_vendor_models": gap}


# Private sentinel so `_pricing_observed_models` can tell "default 30-day
# window" apart from an explicit `since=None` all-history scan.
_PRICING_SCAN_DEFAULT_WINDOW = object()


class _CacheUnreadable(Exception):
    """cache.db exists but could not be read, so the coverage scan saw
    nothing it can vouch for (#787 / #861)."""


def _cache_read_failed(exc: BaseException) -> bool:
    """True when EXC means cache.db could not be read now. False when the
    store is absent or only lacks a table or column (an older schema), which
    the scan reads as "no observed models", as it always has."""
    if (getattr(exc, "reason", None) == "absent"
            and not os.path.lexists(_cctally_core.CACHE_DB_PATH)):
        return False
    if isinstance(exc, _cctally_core.StoreUnavailable):
        return True
    if isinstance(exc, sqlite3.OperationalError) and str(exc).startswith(
            ("no such table", "no such column")):
        return False
    return True


#: #1216 §5.4: the windowed scan's per-model seeks. The replaced
#: ``GROUP BY model`` over ``timestamp_utc >= ?`` read every row of the
#: covering index ``(model, timestamp_utc, ...)`` (migration 047), because
#: the range sits on its second column. The recursive CTE enumerates the
#: distinct non-NULL models through ``MIN(model) ... WHERE model > prior``
#: (index seeks) and, per model, counts and sums ``model = m AND
#: timestamp_utc >= ?`` (an index range search). Literal per table, so no
#: read target is interpolated.
_CLAUDE_TOKEN_SUM = (
    "COALESCE(input_tokens,0)+COALESCE(output_tokens,0)+"
    "COALESCE(cache_create_tokens,0)+COALESCE(cache_read_tokens,0)")
_CODEX_TOKEN_SUM = "COALESCE(total_tokens,0)"
_WINDOWED_CLAUDE_MODELS_SQL = (
    "WITH RECURSIVE m(model) AS ("
    " SELECT (SELECT MIN(model) FROM session_entries"
    " WHERE model IS NOT NULL)"
    " UNION ALL"
    " SELECT (SELECT MIN(t.model) FROM session_entries AS t"
    " WHERE t.model > m.model)"
    " FROM m WHERE m.model IS NOT NULL)"
    " SELECT m.model,"
    " (SELECT COUNT(*) FROM session_entries AS c"
    " WHERE c.model = m.model AND c.timestamp_utc >= ?1),"
    " (SELECT SUM(" + _CLAUDE_TOKEN_SUM + ") FROM session_entries AS s"
    " WHERE s.model = m.model AND s.timestamp_utc >= ?1)"
    " FROM m WHERE m.model IS NOT NULL")
_WINDOWED_CODEX_MODELS_SQL = (
    "WITH RECURSIVE m(model) AS ("
    " SELECT (SELECT MIN(model) FROM codex_session_entries"
    " WHERE model IS NOT NULL)"
    " UNION ALL"
    " SELECT (SELECT MIN(t.model) FROM codex_session_entries AS t"
    " WHERE t.model > m.model)"
    " FROM m WHERE m.model IS NOT NULL)"
    " SELECT m.model,"
    " (SELECT COUNT(*) FROM codex_session_entries AS c"
    " WHERE c.model = m.model AND c.timestamp_utc >= ?1),"
    " (SELECT SUM(" + _CODEX_TOKEN_SUM + ") FROM codex_session_entries AS s"
    " WHERE s.model = m.model AND s.timestamp_utc >= ?1)"
    " FROM m WHERE m.model IS NOT NULL")
#: provider -> (table, token sum, covering index, windowed statement).
_PRICING_SCAN_TABLES = (
    ("claude", "session_entries", _CLAUDE_TOKEN_SUM,
     "idx_entries_model_time", _WINDOWED_CLAUDE_MODELS_SQL),
    ("codex", "codex_session_entries", _CODEX_TOKEN_SUM,
     "idx_codex_entries_model_time", _WINDOWED_CODEX_MODELS_SQL),
)


def _binary_model_order(model):
    """The BINARY collation order of a ``model`` value, which the replaced
    ``GROUP BY model`` follows reading the covering index: numeric, then
    text, then blob, each text and blob by its bytes."""
    if isinstance(model, str):
        return (1, model.encode("utf-8", "surrogatepass"))
    if isinstance(model, (bytes, bytearray, memoryview)):
        return (2, bytes(model))
    return (0, model)


def _windowed_observed_model_rows(conn, index, windowed, grouped, cutoff_iso):
    """The windowed scan's ``(model, count, sum)`` rows of one table, in
    ``GROUP BY model`` order, read in ONE diagnostic unit (#1216 §5.4).

    The windowed form runs only when the table's covering index exists
    (checked by name inside the unit); without it each correlated aggregate
    would scan history, so the replaced statement runs. A `sqlite3.Error`
    from the windowed statement while the unit's SQLite transaction is
    still live runs the replaced statement on the same snapshot: the CTE
    decodes every model, the replaced statement only the window's, and its
    result and errors are then exactly the replaced code's (review F4). An
    error after SQLite ended the transaction (an I/O error) propagates to
    the existing failure path (review N5)."""
    conn.execute("BEGIN")
    try:
        indexed = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
            (index,)).fetchone() is not None
        if indexed:
            try:
                rows = conn.execute(windowed, (cutoff_iso,)).fetchall()
            except sqlite3.Error:
                if not conn.unit_in_transaction():
                    raise
            else:
                return sorted(
                    (tuple(row) for row in rows if row[1]),
                    key=lambda row: _binary_model_order(row[0]))
        return conn.execute(grouped, (cutoff_iso,)).fetchall()
    finally:
        conn.execute("ROLLBACK")


def _pricing_observed_models(now_utc, *, since=_PRICING_SCAN_DEFAULT_WINDOW,
                             report_unreadable=False):
    """Read-only scan of the session-entry cache for observed models.

    Returns a list of ``(provider, model, entry_count, token_total)`` tuples,
    one per DISTINCT model seen in ``cache.db`` (Claude ``session_entries`` +
    Codex ``codex_session_entries``). By default it scans the trailing 30-day
    window relative to ``now_utc`` (the `doctor` coverage signal — recent =
    actionable). Pass ``since=<datetime>`` to widen/narrow the window, or
    ``since=None`` explicitly for an all-history scan (used by `pricing-check`).

    Read-only / no-mutation contract (spec §5.1): mirrors the freshness read
    in this same function — guard on ``CACHE_DB_PATH.exists()``, raw
    ``sqlite3.connect`` (NEVER ``open_cache_db()`` / ``sync_cache()`` /
    ``load_config()`` / ``ensure_dirs()``), and treat a missing table/column as
    "no observed models" rather than crashing. ``doctor --json`` on a virgin
    HOME must not create ``APP_DIR`` — regression
    ``test_pricing_observed_models_no_mutation_on_fresh_home``.

    ``report_unreadable=True`` (`pricing-check`) raises ``_CacheUnreadable``
    when cache.db exists but cannot be read (corrupt, under maintenance,
    busy, refused), instead of returning the empty list that would read as
    "all observed models priced". An absent store, or one without a table,
    still returns what it found.
    """
    out: list = []
    if not _cctally_core.CACHE_DB_PATH.exists():
        return out
    # Sentinel: the 30-day window is the default; `since=False` is not a
    # supported value, so distinguish "caller wants all-history" (None) from
    # "caller did not pass since" via a private marker.
    if since is _PRICING_SCAN_DEFAULT_WINDOW:
        cutoff_iso = (now_utc - dt.timedelta(days=30)).isoformat()
    elif since is None:
        cutoff_iso = None  # all-history
    else:
        cutoff_iso = since.isoformat()
    # #787 / #861: each statement is one diagnostic cache session with no
    # startup phase, so the scan never creates, migrates or writes cache.db
    # (the owner connect it replaces created a missing file) and reads
    # whatever schema the store has, as that connect did.
    import _cctally_store_access as _store_access
    try:
        conn = _store_access.statement_reader(
            "cache", startup=False, policy="diagnostic")
    except sqlite3.Error as exc:
        if report_unreadable and _cache_read_failed(exc):
            raise _CacheUnreadable(str(exc)) from exc
        return out
    try:
        # Token-sum expressions (`_PRICING_SCAN_TABLES`) use the ACTUAL
        # cache column names from bin/_cctally_db.py::_apply_cache_schema
        # (verified — Claude uses cache_create_tokens, NOT
        # cache_creation_tokens; Codex carries a materialized total_tokens
        # covering input/cache/output/reasoning).
        for provider, table, tok_expr, index, windowed in (
                _PRICING_SCAN_TABLES):
            where = "model IS NOT NULL"
            params: tuple = ()
            if cutoff_iso is not None:
                where = "timestamp_utc >= ? AND " + where
                params = (cutoff_iso,)
            grouped = (f"SELECT model, COUNT(*), SUM({tok_expr}) FROM {table} "
                       f"WHERE {where} GROUP BY model")
            try:
                if cutoff_iso is not None:
                    rows = _windowed_observed_model_rows(
                        conn, index, windowed, grouped, cutoff_iso)
                else:
                    rows = conn.execute(grouped, params).fetchall()
            except sqlite3.DatabaseError as exc:
                # A missing table/column, or a cache.db that is absent or
                # not readable now: treat as none, as a failed open did.
                if report_unreadable and _cache_read_failed(exc):
                    raise _CacheUnreadable(str(exc)) from exc
                rows = []
            for model, cnt, toks in rows:
                out.append((provider, model, int(cnt or 0), int(toks or 0)))
    finally:
        conn.close()
    return out


# ── Antigravity legs (#1144 S1 spec §6.9.3) ─────────────────────────────
#
# Coverage scans every retained `antigravity_attempts` row through the one
# pricing kernel (`price_antigravity_attempt`) inside one diagnostic read
# snapshot (no create, migrate, sync or witness write), and reports the
# §6.10 coverage result over every lineage. Drift compares the card active
# on the check date with LiteLLM `gemini/<model>`; shape runs
# `check_antigravity_table_shapes`. The legacy legs above are unchanged.

_AG_ACTIONABLE = frozenset(("unknown_model", "token_relation_unverified",
                            "cache_write_price_unavailable"))
_AG_INFORMATIONAL_DETAILS = frozenset(("ambiguous_effective_time", "unevidenced_gap"))
_AG_SCAN_COLUMNS = (
    "model", "timestamp_utc", "time_state", "input_tokens", "output_tokens",
    "cache_write_tokens", "cache_read_tokens", "thinking_tokens",
    "visible_output_tokens", "lane_presence", "lane_conflict", "vector_state",
    "conflict", "lineage_root_key")
#: Card rate field -> LiteLLM per-token field (the base card).
_AG_LITELLM_FIELDS = (("input", "input_cost_per_token"),
                      ("output", "output_cost_per_token"),
                      ("cache_read", "cache_read_input_token_cost"))


def _antigravity_actionable(reason: str, detail) -> bool:
    if reason in _AG_ACTIONABLE:
        return True
    return reason == "no_dated_price" and detail not in _AG_INFORMATIONAL_DETAILS


def _antigravity_all_lineages(conn, ingest):
    """A selection over every lineage and root the ledger holds, keyed on the
    default discovery's digest for its receipt."""
    roots = tuple(sorted(r for (r,) in conn.execute(
        "SELECT root_path FROM antigravity_roots")))
    lineages = {k for (k,) in conn.execute(
        "SELECT DISTINCT lineage_root_key FROM antigravity_attempts") if k}
    lineages |= {k for (k,) in conn.execute(
        "SELECT DISTINCT lineage_root_key FROM antigravity_profiles") if k}
    profiles = tuple(sorted(int(i) for (i,) in conn.execute(
        "SELECT profile_id FROM antigravity_profiles")))
    discovery = ingest.default_discovery()
    return ingest.Selection(
        digest=ingest.selection_digest(discovery), profile_paths=discovery.profile_paths,
        root_paths=roots, profile_ids=profiles, lineage_keys=tuple(sorted(lineages)),
        lineage_warnings=ingest._lineage_warnings(conn, sorted(lineages)))


def _antigravity_coverage_leg():
    """``(status, rows, coverage_complete)``: ``unavailable`` when cache.db
    exists but cannot be read; ``ok`` with no rows when the store or the 059
    tables are absent (nothing retained to vouch for)."""
    import _cctally_antigravity_ingest as ingest
    import _cctally_db
    import _cctally_store_access as _store_access
    import _lib_antigravity_report as report
    import _lib_pricing
    if not _cctally_core.CACHE_DB_PATH.exists():
        return "ok", [], False
    try:
        reader = _store_access.statement_reader(
            "cache", startup=False, policy="diagnostic")
    except sqlite3.Error as exc:
        if _cache_read_failed(exc):
            return "unavailable", [], False
        return "ok", [], False
    try:
        reader.execute("BEGIN")
        if not _cctally_db.accounting_admits_antigravity(reader):
            return "ok", [], False
        rows = reader.execute(
            "SELECT " + ", ".join(_AG_SCAN_COLUMNS) + " FROM antigravity_attempts"
        ).fetchall()
        attempts = [dict(zip(_AG_SCAN_COLUMNS, row)) for row in rows]
        selection = _antigravity_all_lineages(reader, ingest)
        coverage = report.antigravity_coverage(
            reader, selection, None, attempts=[
                a for a in attempts if a["time_state"] == "resolved"])
    except sqlite3.DatabaseError as exc:
        if _cache_read_failed(exc):
            return "unavailable", [], False
        return "ok", [], False
    finally:
        try:
            if reader.in_transaction:
                reader.rollback()
        finally:
            reader.close()
    groups: dict = {}
    for attempt in attempts:
        price = _lib_pricing.price_antigravity_attempt(attempt)
        if price.nano_usd is not None:
            continue
        model = (_lib_pricing.normalize_antigravity_model(attempt["model"])
                 or report.UNRESOLVED_MODEL_LABEL)
        actionable = _antigravity_actionable(price.reason, price.detail)
        group = groups.setdefault((model, price.reason, actionable), {
            "model": model, "reason": price.reason, "actionable": actionable,
            "calls": 0, "tokenTotal": 0, "details": set()})
        group["calls"] += 1
        group["tokenTotal"] += sum(int(attempt[lane] or 0) for lane in (
            "input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens"))
        if price.detail:
            group["details"].add(price.detail)
    out = []
    for key in sorted(groups, key=lambda k: (k[0], k[1], not k[2])):
        group = groups[key]
        group["details"] = sorted(group["details"])
        out.append(group)
    return "ok", out, coverage.coverage_complete


def _antigravity_scope_litellm(litellm: dict) -> dict:
    """``{model: entry}`` for the LiteLLM ``gemini/<model>`` entries whose
    ``litellm_provider`` is ``gemini`` (the developer API, never Vertex)."""
    out = {}
    for name, entry in (litellm or {}).items():
        if (isinstance(entry, dict) and name.startswith("gemini/")
                and entry.get("litellm_provider") == "gemini"):
            out[name[len("gemini/"):]] = entry
    return out


def _antigravity_tier_suffix(threshold: int) -> str:
    return (f"_above_{threshold // 1000}k_tokens" if threshold % 1000 == 0
            else f"_above_{threshold}_tokens")


def _antigravity_drift(litellm: dict, as_of) -> list:
    """Per-token drift of each card active at ``as_of`` (historical and
    redirect cards excluded) against LiteLLM; tier fields only when the
    upstream entry declares the same threshold."""
    from decimal import Decimal, InvalidOperation
    import _lib_pricing
    scoped = _antigravity_scope_litellm(litellm)
    million = Decimal(1_000_000)
    out = []
    for model in sorted(_lib_pricing.ANTIGRAVITY_MODEL_PRICING):
        card = _lib_pricing.antigravity_active_card(model, as_of)
        upstream = scoped.get(model)
        if card is None or upstream is None:
            continue
        pairs = [(field, key, getattr(card, field)) for field, key in _AG_LITELLM_FIELDS]
        if card.tier is not None:
            suffix = _antigravity_tier_suffix(card.tier_threshold)
            if any(key + suffix in upstream for _f, key in _AG_LITELLM_FIELDS):
                pairs += [(f"{field}{suffix}", key + suffix, getattr(card.tier, field))
                          for field, key in _AG_LITELLM_FIELDS]
        for field, key, ours in pairs:
            theirs = upstream.get(key)
            if theirs is None or ours is None:
                continue
            try:
                differs = Decimal(repr(float(theirs))) * million != ours
            except (InvalidOperation, TypeError, ValueError):
                differs = True
            if differs:
                out.append({"model": model, "field": field,
                            "ours": float(ours / million), "theirs": theirs})
    return out


def cmd_pricing_check(args: argparse.Namespace) -> int:
    """`cctally pricing-check` — detect stale/missing embedded pricing.

    Three independently-degrading legs (spec §5.2):
      1. coverage (offline, ALL-HISTORY) — models in cache.db we can't price.
      2. drift (network, LiteLLM) — embedded value vs LiteLLM (direction-aware
         + allowlist-suppressed).
      3. existence (network, Anthropic `/v1/models`) — vendor models absent
         from our table.

    Exit-code precedence (spec invariant #1, §5.2):
      1 — ANY actionable finding (coverage gap OR value_drift OR
          missing_from_us OR an existence gap), EVEN IF a network leg
          degraded. Findings always win over degradation.
      0 — NO actionable findings (fully clean OR partially/fully degraded
          but nothing actionable). JSON still carries status=degraded.
      2 — argument/usage error (argparse handles before we run).

    ``status`` (ok|degraded) reports check COMPLETENESS; the exit code
    reports whether the operator must ACT. They are orthogonal: a degraded
    leg never masks a finding and never fabricates one.
    """
    c = _cctally()
    now_utc = _command_as_of()
    status = "ok"
    degraded: list[str] = []

    # 1. Coverage — offline, all-history (since=None). Read-only scan; any
    #    failure degrades to [] (the scan itself swallows DB errors). A
    #    cache.db that exists but cannot be read degrades the check (`cache`)
    #    rather than reporting every observed model as priced (#787 / #861).
    try:
        observed = _pricing_observed_models(
            now_utc, since=None, report_unreadable=True)
        coverage = _lib_pricing_check.classify_coverage(
            observed,
            lambda m: c._resolve_model_pricing(m, warn=False),
            c._is_codex_fallback,
        )
    except _CacheUnreadable:
        coverage = []
        status = "degraded"
        degraded.append("cache")
    except Exception:
        coverage = []

    import _lib_pricing
    ag_status, ag_coverage, ag_complete = _antigravity_coverage_leg()
    if ag_status == "unavailable":
        # The same unreadable store the legacy coverage leg reports as
        # `cache`: one degraded component, never a second name for it.
        status = "degraded"
        if "cache" not in degraded:
            degraded.append("cache")
    ag_shape = [{"model": f.model, "problem": f.problem}
                for f in _lib_pricing.check_antigravity_table_shapes()]
    ag_drift: list = []

    drift = {"value_drift": [], "missing_from_us": [], "ahead_of_litellm": []}
    existence = {"status": "skipped", "unpriced_vendor_models": []}
    # staleSuppressions is network-derived (needs the LiteLLM scoped table), so
    # under --offline it is SKIPPED, not degraded — matching the offline branch,
    # which leaves degraded_components empty (#279 S7 W7). expiredSuppressions is
    # date-derived and runs OFFLINE too, off the _command_as_of() clock seam.
    stale_suppressions: list = []
    expired_suppressions = _lib_pricing_check.expired_allowlist_entries(
        c.PRICING_DRIFT_ALLOWLIST, now_utc,
    )

    if not args.offline:
        litellm, ok = _fetch_litellm_prices()
        if ok:
            scoped = _lib_pricing_check.scope_litellm(litellm)
            res = _lib_pricing_check.diff_pricing(
                c.CLAUDE_MODEL_PRICING, c.CODEX_MODEL_PRICING,
                scoped, c.PRICING_DRIFT_ALLOWLIST,
            )
            drift = {
                "value_drift": [dataclasses.asdict(r) for r in res.value_drift],
                "missing_from_us": list(res.missing_from_us),
                "ahead_of_litellm": list(res.ahead_of_litellm),
            }
            stale_suppressions = _lib_pricing_check.stale_allowlist_entries(
                c.PRICING_DRIFT_ALLOWLIST, c.CLAUDE_MODEL_PRICING,
                c.CODEX_MODEL_PRICING, scoped,
            )
            ag_drift = _antigravity_drift(litellm, now_utc)
        else:
            status = "degraded"
            degraded.append("litellm")
        existence = _pricing_existence_check()
        if existence["status"] == "degraded":
            status = "degraded"
            degraded.append("models_api")

    # Actionable = any finding on a leg that ran. `ahead_of_litellm` is
    # NEVER actionable (invariant #2). A degraded leg contributes no finding.
    # A stale OR expired suppression is actionable (remove the allowlist entry /
    # re-sync the snapshot) — both wired in explicitly (#279 S7 W7).
    actionable = (
        bool(coverage)
        or bool(drift["value_drift"])
        or bool(drift["missing_from_us"])
        or bool(existence["unpriced_vendor_models"])
        or bool(stale_suppressions)
        or bool(expired_suppressions)
        or any(row["actionable"] for row in ag_coverage)
        or bool(ag_drift)
        or bool(ag_shape)
    )

    payload = {
        "schemaVersion": 1,
        "status": status,
        "degraded_components": degraded,
        "snapshotDate": c.PRICING_SNAPSHOT_DATE,
        "coverage": [dataclasses.asdict(g) for g in coverage],
        "drift": drift,
        "existence": existence,
        # Additive keys on the existing schemaVersion 1 envelope (no bump — CLI
        # contract additive rule). staleSuppressions: allowlist entries whose
        # divergence no longer exists (network). expiredSuppressions: allowlist
        # entries past their `expires` cutover (date).
        "staleSuppressions": list(stale_suppressions),
        "expiredSuppressions": list(expired_suppressions),
        "litellmSource": c.LITELLM_PRICES_URL,
        # #1144 S1 §6.9.3: the additive Antigravity leg (schemaVersion 1).
        "antigravity": {
            "status": ag_status,
            "coverage": ag_coverage,
            "coverageComplete": ag_complete,
            "drift": ag_drift,
            "shape": ag_shape,
            "snapshotDate": _lib_pricing.ANTIGRAVITY_PRICING_SNAPSHOT_DATE,
        },
    }

    # #1185: additive, and absent while price updates are off.
    facts = c._cctally_pricing_pack.facts()
    if facts is not None:
        payload["revision"] = facts

    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _render_pricing_check_text(payload, offline=args.offline, actionable=actionable)

    return 1 if actionable else 0


def _render_pricing_check_text(payload: dict, *, offline: bool, actionable: bool) -> None:
    """Human-readable render of the pricing-check payload. JSON is the
    machine contract; this is a readable summary for interactive use."""
    out = sys.stdout.write
    status = payload["status"]
    out(f"pricing-check  (snapshot {payload['snapshotDate']})\n")
    if status == "degraded":
        out(f"  status: degraded — incomplete check "
            f"({', '.join(payload['degraded_components'])} unavailable)\n")
    else:
        out("  status: ok\n")
    facts = payload.get("revision")
    downloaded = facts is not None and facts["source"] == "downloaded"
    if downloaded:
        revision = facts["revision"]
        out(f"  prices: downloaded (Claude and Codex {revision['claudeCodex']}, "
            f"Antigravity {revision['antigravity']})\n")

    cov = payload["coverage"]
    if cov:
        out(f"\n  Coverage gaps ({len(cov)} model(s) we cannot price exactly):\n")
        for g in cov:
            kind = ("unpriced ($0)" if g["kind"] == "unpriced"
                    else "approximated via gpt-5")
            entries = g["entry_count"]
            noun = "entry" if entries == 1 else "entries"
            out(f"    • {g['model']} ({g['provider']}): {entries} "
                f"{noun} / {g['token_total']} tokens — {kind}\n")
    elif "cache" in payload["degraded_components"]:
        out("\n  Coverage: unavailable (cache.db could not be read).\n")
    else:
        out("\n  Coverage: all observed models priced.\n")

    if offline:
        out("\n  (offline — network drift + existence legs skipped)\n")
    else:
        vd = payload["drift"]["value_drift"]
        mu = payload["drift"]["missing_from_us"]
        if vd:
            out(f"\n  Value drift vs LiteLLM ({len(vd)} field(s)):\n")
            for d in vd:
                out(f"    • {d['model']}.{d['field']}: ours={d['ours']} "
                    f"litellm={d['theirs']}\n")
        if mu:
            out(f"\n  Models LiteLLM prices but we don't ({len(mu)}):\n")
            for m in mu:
                out(f"    • {m}\n")
        if not vd and not mu and "litellm" not in payload["degraded_components"]:
            kind = "downloaded" if downloaded else "embedded"
            out(f"\n  Drift: {kind} pricing matches LiteLLM.\n")
        ex = payload["existence"]
        if ex["status"] == "ok":
            gap = ex["unpriced_vendor_models"]
            if gap:
                out(f"\n  Vendor models not in our table ({len(gap)}):\n")
                for m in gap:
                    out(f"    • {m}\n")
            else:
                out("\n  Existence: all vendor models priced.\n")
        elif ex["status"] == "degraded":
            out("\n  Existence: /v1/models unavailable (skipped).\n")
        stale = payload.get("staleSuppressions") or []
        if stale:
            out(f"\n  Stale suppressions ({len(stale)}) — the divergence no "
                f"longer exists, remove the allowlist entry:\n")
            for e in stale:
                fld = f".{e['field']}" if e.get("field") else ""
                out(f"    • {e['model']}{fld}\n")

    # Expired suppressions are date-derived, so they render in BOTH offline and
    # online modes.
    expired = payload.get("expiredSuppressions") or []
    if expired:
        out(f"\n  Expired suppressions ({len(expired)}) — past their `expires` "
            f"cutover, remove the allowlist entry / re-sync the snapshot:\n")
        for e in expired:
            fld = f".{e['field']}" if e.get("field") else ""
            out(f"    • {e['model']}{fld} (expired {e.get('expires')})\n")

    _render_antigravity_section(payload["antigravity"], out)

    # Single-sourced from cmd_pricing_check's exit-code predicate (don't
    # recompute the four-clause boolean here — it would drift).
    if actionable:
        out("\n  Action: review CLAUDE_MODEL_PRICING / CODEX_MODEL_PRICING; "
            "bump PRICING_SNAPSHOT_DATE on sync.\n")


def _render_antigravity_section(leg: dict, out) -> None:
    """The Antigravity section (§6.9.3), only when it has a finding, so a
    clean run's text is byte-identical to the legacy output."""
    actionable_rows = [r for r in leg["coverage"] if r["actionable"]]
    if not (actionable_rows or leg["drift"] or leg["shape"]):
        return
    out(f"\n  Antigravity  (snapshot {leg['snapshotDate']})\n")
    for row in leg["coverage"]:
        noun = "call" if row["calls"] == 1 else "calls"
        out(f"    • {row['model']}: {row['calls']} {noun} / {row['tokenTotal']} tokens"
            f" — unpriced (excluded from Cost) ({row['reason']})\n")
    for d in leg["drift"]:
        out(f"    • ANTIGRAVITY_MODEL_PRICING {d['model']}.{d['field']}: "
            f"ours={d['ours']} litellm={d['theirs']}\n")
    for f in leg["shape"]:
        out(f"    • ANTIGRAVITY_MODEL_PRICING {f['model']}: {f['problem']}\n")
    if actionable_rows or leg["drift"] or leg["shape"]:
        out("    Action: review ANTIGRAVITY_MODEL_PRICING; bump "
            "ANTIGRAVITY_PRICING_SNAPSHOT_DATE on sync.\n")
