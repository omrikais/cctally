"""#195 gate P1-5: a read site that forgets the split does not raise, warn, or
move a golden — it silently under-prices. These are the three layers that make
that impossible.

#1231 adds the same protection for a request's TIME, which selects the Claude
4.6 card: a call that forgets it raises, and the scan below finds that call
before a user does, because the status line's cost loops swallow the error."""
import ast, pathlib, re, pytest
import importlib.util

BIN = pathlib.Path(__file__).resolve().parents[1] / "bin"
_SPEC = importlib.util.spec_from_file_location("_lib_pricing", BIN / "_lib_pricing.py")
pricing = importlib.util.module_from_spec(_SPEC); _SPEC.loader.exec_module(pricing)


def _scanned_sources():
    """Every Python source in bin/ — INCLUDING the extension-less entry point.

    `bin/cctally` is a Python module in everything but its filename, and it
    still holds cost-feeding code (`_usage_entry_from_joined`). A `*.py` glob
    silently skips it, which is exactly how a hand-rolled usage dict shipped
    past both scanners in the #195 gate."""
    return sorted(BIN.glob("*.py")) + [BIN / "cctally"]

# Usage dicts that legitimately never feed the cost engine.
# NON-VACUITY: every entry must still match a real site (see the guard tests).
ALLOWLIST = {
    # The Codex source adapter: `cache_creation_input_tokens` is structurally 0
    # (CODEX_MODEL_PRICING has no cache_creation leg) and the wrapper supplies
    # cache_saved_usd / cache_wasted_usd / cache_net_usd explicitly, so
    # _compute_entry_cache_dollars is never reached for these entries.
    ("_cctally_dashboard_sources.py", "Codex adapter — no cache_creation leg"),
    ("_lib_pricing.py", "claude_usage_dict itself — the canonical builder"),
}


WIRE_SHAPE_ALLOWLIST = {
    "_fixture_builders.py":
        "shared synthetic Claude JSONL emitter consumed by ingest tests",
    "build-bench-fixtures.py":
        "synthetic Claude JSONL benchmark input",
    "build-codex-parity-fixtures.py":
        "synthetic Claude reference transcript beside Codex parity data",
    "build-conversation-fixtures.py":
        "synthetic Claude transcripts that cache-sync reads",
    "build-e2e-fixtures.py":
        "synthetic Claude conversation JSONL for end-to-end fixtures",
    "build-migrations-fixtures.py":
        "synthetic Claude JSONL used to seed migration fixtures",
    "build-statusline-fixtures.py":
        "synthetic Claude JSONL used by statusline fixtures",
}


def _is_wire_shape_emitter(name: str) -> bool:
    """Return whether one proven file emits Anthropic wire-format `usage`.

    These objects are input to `_classify_cost_entry`, not cost-feeding dicts.
    Routing them through `claude_usage_dict` would change the wire shape.
    """
    return name in WIRE_SHAPE_ALLOWLIST


# Display-only SELECT projections: they read `cache_create_tokens` to RENDER
# token counts, never to compute cost. Keyed on the exact projection text (not
# the filename) so a cost-bearing SELECT in the SAME file stays covered —
# `_lib_conversation_query.py` has both.
SELECT_ALLOWLIST = {
    ('"SELECT msg_id, req_id, input_tokens, output_tokens, "\n'
     '               "cache_create_tokens, cache_read_tokens, speed, timestamp_utc "'):
        "_turn_usage_map feeds display-only cache savings/rebuild estimates; "
        "effective speed is authoritative, but a reconstructed lost-prefix "
        "subset has no authoritative mapping to the row's 5m/1h write split",
    ('"SELECT cache_create_tokens, cache_read_tokens '):
        "_fixture_builders self-check of the param -> column mapping",
    ('(SELECT COALESCE(MAX(mutation_seq), 0) + 1 '):
        "not a projection at all — the mutation_seq subquery of an INSERT whose "
        "column list happens to name cache_create_tokens within the scan window",
    ('"WHERE cache_create_tokens > 0 AND cache_create_1h_tokens IS NULL"'):
        "_validate_cache_rows completeness probe — counts unknown TTL splits; "
        "it never computes cost",
    ('_CLAUDE_TOKEN_SUM = (\n    "COALESCE(input_tokens,0)+COALESCE(output_tokens,0)+"'):
        "#1216 §5.4: `_cctally_pricing_check`'s windowed pricing-coverage "
        "scan (`_WINDOWED_CLAUDE_MODELS_SQL`) sums raw TOKEN COUNTS per "
        "observed model to report which models lack pricing; it never "
        "computes USD (the replaced `GROUP BY model` read the same sum "
        "through an interpolated table name the scan could not see)",
    ('" cache_create_tokens, cache_create_1h_tokens, cache_read_tokens"'):
        "the #661 quota token projection, in bin/_cctally_quota_model.py and "
        "bin/build-quota-evidence-corpus.py and nowhere else today. It sums "
        "WEIGHTED TOKEN UNITS for the subscription quota meter and never "
        "computes USD, so the effective pricing tier does not enter its "
        "arithmetic; it does fetch the 1h split, which its class weights do "
        "use. Whether the quota meter itself weights fast-mode tokens "
        "differently is an open question #661 S1 did not answer, recorded as "
        "a residual rather than assumed either way",
}


def test_builder_requires_the_split_keyword():
    """Layer 1: an omission is a TypeError at call time, not silent mispricing."""
    with pytest.raises(TypeError):
        pricing.claude_usage_dict(
            speed=None, input_tokens=1, cache_creation_tokens=10)


def test_builder_requires_the_speed_keyword():
    """Layer 1: every cost-feeding usage dict declares effective speed."""
    with pytest.raises(TypeError):
        pricing.claude_usage_dict(
            cache_1h_tokens=None, input_tokens=1, cache_creation_tokens=10)


def _conversation_query():
    """`_lib_conversation_query` imports several bin/ siblings by bare name."""
    import sys
    if str(BIN) not in sys.path:
        sys.path.insert(0, str(BIN))
    import _lib_conversation_query
    return _lib_conversation_query


def test_entry_cost_requires_the_split_keyword():
    """Layer 1, second wrapper. `_entry_cost` is a thin shim over the builder,
    so a defaulted split there re-opens exactly the hazard the required keyword
    closes: a future caller that forgets it degrades SILENTLY. It has one
    caller today — the cost of keeping it required is one keyword."""
    q = _conversation_query()
    with pytest.raises(TypeError):
        q._entry_cost(
            "claude-opus-5", 1, 1, 10, 1, None, speed=None, request_at=None)


def test_entry_cost_requires_the_speed_keyword():
    """The conversation row shim must not silently default the speed tier."""
    q = _conversation_query()
    with pytest.raises(TypeError):
        q._entry_cost(
            "claude-opus-5", 1, 1, 10, 1, None, cc_1h=None, request_at=None)


def test_builder_omits_the_key_when_split_is_none():
    d = pricing.claude_usage_dict(
        speed=None, cache_creation_tokens=10, cache_1h_tokens=None)
    assert "cache_creation_1h_input_tokens" not in d


def test_builder_sets_the_key_when_split_is_known():
    d = pricing.claude_usage_dict(
        speed=None, cache_creation_tokens=10, cache_1h_tokens=4)
    assert d["cache_creation_1h_input_tokens"] == 4


def test_builder_sets_speed_only_when_retained():
    absent = pricing.claude_usage_dict(speed=None, cache_1h_tokens=None)
    fast = pricing.claude_usage_dict(speed="fast", cache_1h_tokens=None)
    assert "speed" not in absent
    assert fast["speed"] == "fast"


def _literal_usage_dicts():
    """Layer 2: find hand-rolled usage dicts that bypass the builder."""
    hits = []
    for path in _scanned_sources():
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            keys = {k.value for k in node.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)}
            if {"cache_creation_input_tokens", "cache_read_input_tokens"} <= keys:
                hits.append((path.name, node.lineno))
    return hits


def _unexpected_literal_usage_dicts(hits=None):
    """Return cost-like dict sites that have no exact justified exemption."""
    if hits is None:
        hits = _literal_usage_dicts()
    return [
        (name, line)
        for name, line in hits
        if not any(name == allowed for allowed, _ in ALLOWLIST)
        and not _is_wire_shape_emitter(name)
    ]


def test_no_hand_rolled_usage_dicts_outside_the_builder():
    unexpected = _unexpected_literal_usage_dicts()
    assert unexpected == [], (
        "these sites build a usage dict by hand and will silently under-price; "
        f"route them through claude_usage_dict: {unexpected}")


def _stale_wire_shape_allowlist_entries(live=None):
    if live is None:
        live = {name for name, _ in _literal_usage_dicts()}
    return set(WIRE_SHAPE_ALLOWLIST) - set(live)


def test_wire_shape_carve_out_rejects_an_unlisted_builder():
    """A new builder's cost-like dict reaches the scanner's offender list."""
    hit = ("build-unlisted-wire-shape.py", 41)
    assert _unexpected_literal_usage_dicts([hit]) == [hit]


def test_wire_shape_carve_out_reports_each_stale_entry():
    """Removing one live emitter makes that exact allowlist entry stale."""
    live = set(WIRE_SHAPE_ALLOWLIST)
    removed = "build-bench-fixtures.py"
    live.remove(removed)
    assert _stale_wire_shape_allowlist_entries(live) == {removed}


def _select_offenders():
    offenders = []
    for path in _scanned_sources():
        src = path.read_text(encoding="utf-8", errors="replace")
        for chunk in src.split("FROM session_entries")[:-1]:
            tail = chunk[-800:]
            if "cache_create_tokens" not in tail or "cache_create_1h_tokens" in tail:
                continue
            if any(marker in tail for marker in SELECT_ALLOWLIST):
                continue
            offenders.append(path.name)
    return offenders


def _speed_select_offenders():
    offenders = []
    for path in _scanned_sources():
        src = path.read_text(encoding="utf-8", errors="replace")
        for chunk in src.split("FROM session_entries")[:-1]:
            tail = chunk[-800:]
            if "cache_create_tokens" not in tail or "speed" in tail:
                continue
            if any(marker in tail for marker in SELECT_ALLOWLIST):
                continue
            offenders.append(path.name)
    return offenders


def test_session_entries_cost_selects_carry_the_split_column():
    """Layer 2b: routing through the builder is useless if the SELECT that
    feeds it never fetched the column."""
    offenders = _select_offenders()
    assert offenders == [], (
        "these SELECTs read cache_create_tokens for cost without the 1h column: "
        f"{sorted(set(offenders))}")


def test_session_entries_cost_selects_carry_the_speed_column():
    """A cost-bearing projection must retain the authoritative effective tier."""
    offenders = _speed_select_offenders()
    assert offenders == [], (
        "these SELECTs read cache_create_tokens for cost without speed: "
        f"{sorted(set(offenders))}")


def test_select_allowlist_is_non_vacuous():
    """Every allowlisted projection must still exist verbatim in bin/."""
    blob = "".join(p.read_text(encoding="utf-8", errors="replace")
                   for p in _scanned_sources())
    stale = [m for m in SELECT_ALLOWLIST if m not in blob]
    assert stale == [], f"stale SELECT allowlist entries: {stale}"


# --- #1231: every pricing call states the request's time ---------------------

_TIMED_PRICING_CALLS = {
    "_calculate_entry_cost", "_select_claude_request_card",
    "_compute_entry_cache_dollars", "_entry_cost",
    "_cache_failure_wasted_usd", "_cache_read_saved_usd",
    "claude_cost", "claude_cache_dollars", "cost_calculator",
}
_RECONCILE = BIN / "cctally-reconcile-test"
# The only callers that price at an UNKNOWN time, spec §4.4: released migrations
# whose stored amounts must not change, and the oracle that recomputes them.
_UNKNOWN_TIME_CALLERS = [
    ("_cctally_db.py", "_008_recompute_weekly_cost_snapshots_dedup_fix"),
    ("_cctally_db.py", "_009_recompute_five_hour_blocks_dedup_fix"),
    ("_cctally_db.py", "_010_recompute_percent_milestones_dedup_fix"),
    ("_lib_dedup_invariants.py", "recompute"),
]


def test_request_time_is_a_required_keyword_everywhere():
    """Detects a default for the time: the caller that forgets it would report
    the standard card for a request billed at the long-context one."""
    query = _conversation_query()
    import _lib_cache_report
    import _lib_pricing
    import _lib_read_models
    kernels = _lib_read_models.default_pricing()
    usage = _lib_pricing.claude_usage_dict(cache_1h_tokens=None, speed=None)
    card = _lib_pricing.CLAUDE_MODEL_PRICING["claude-opus-4-6"]
    calls = {
        "_calculate_entry_cost": lambda **kw: _lib_pricing
            ._calculate_entry_cost("claude-opus-4-6", usage, **kw),
        "_select_claude_request_card": lambda **kw: _lib_pricing
            ._select_claude_request_card(
                card, input_tokens=1, cache_creation_tokens=0,
                cache_read_tokens=0, speed=None, **kw),
        "_compute_entry_cache_dollars": lambda **kw: _lib_cache_report
            ._compute_entry_cache_dollars(
                "claude-opus-4-6", 0, 1, input_tokens=1,
                pricing=_lib_pricing.CLAUDE_MODEL_PRICING, **kw),
        "_entry_cost": lambda **kw: query._entry_cost(
            "claude-opus-4-6", 1, 1, 0, 1, None, cc_1h=None, speed=None, **kw),
        "_cache_failure_wasted_usd": lambda **kw: query
            ._cache_failure_wasted_usd(
                "claude-opus-4-6", 1, speed=None, prompt_tokens=1, **kw),
        "_cache_read_saved_usd": lambda **kw: query._cache_read_saved_usd(
            "claude-opus-4-6", 1, speed=None, prompt_tokens=1, **kw),
        "claude_cost": lambda **kw: kernels.claude_cost(
            "claude-opus-4-6", usage, "auto", None, **kw),
        "claude_cache_dollars": lambda **kw: kernels.claude_cache_dollars(
            "claude-opus-4-6", 0, 1, input_tokens=1, cache_1h_tokens=None,
            speed=None, **kw),
    }
    assert set(calls) == _TIMED_PRICING_CALLS - {"cost_calculator"}
    for name, call in calls.items():
        call(request_at=None)
        with pytest.raises(TypeError, match="request_at"):
            call()


def _embedded_python(path):
    """Each Python heredoc of a Bash harness."""
    text = path.read_text(encoding="utf-8")
    return [m[2] for m in re.finditer(
        r"<<'(PY[A-Z]*)'[^\n]*\n(.*?)\n\1\n", text, re.DOTALL)]


def _timed_calls(source):
    """``(enclosing function, request_at value node or None)`` for each pricing
    call in ``source``, including calls in a Python program it holds as text.
    The value is None when the call omits the keyword."""
    tree = ast.parse(source)
    aliases = set(_TIMED_PRICING_CALLS)
    for node in ast.walk(tree):
        value = getattr(node, "value", None)
        if (isinstance(node, ast.Assign)
                and getattr(value, "attr", getattr(value, "id", None))
                in _TIMED_PRICING_CALLS):
            aliases |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    found = []

    def walk(node, owner):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = node.name
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name in aliases:
                found.append((owner, next(
                    (k.value for k in node.keywords if k.arg == "request_at"),
                    None)))
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and "\n" in node.value
                and any(f"{n}(" in node.value for n in _TIMED_PRICING_CALLS)):
            try:
                found.extend(_timed_calls(node.value))
            except SyntaxError:
                pass  # prose that names a call, not a program
        for child in ast.iter_child_nodes(node):
            walk(child, owner)

    walk(tree, None)
    return found


def test_every_pricing_call_states_the_requests_time():
    """Detects a call site without the time. It would raise at run time, and
    where the caller swallows the error the entry silently costs $0: the
    status line's session and today totals do exactly that."""
    calls = {}
    for path in _scanned_sources():
        calls[path.name] = _timed_calls(path.read_text(encoding="utf-8"))
    calls[_RECONCILE.name] = [
        call for source in _embedded_python(_RECONCILE)
        for call in _timed_calls(source)]

    # Non-vacuity: the scan still sees a call in each kind of source it reads.
    for name in ("cctally", "_cctally_statusline.py", "_lib_cache_report.py",
                 "_lib_read_models.py", "_lib_conversation_query.py",
                 _RECONCILE.name):
        assert calls[name], f"the scan found no pricing call in {name}"

    omitted = [(name, owner) for name, found in calls.items()
               for owner, at in found if at is None]
    assert omitted == [], f"these calls omit request_at: {omitted}"
    unknown = {(name, owner) for name, found in calls.items()
               for owner, at in found
               if isinstance(at, ast.Constant) and at.value is None}
    assert unknown == set(_UNKNOWN_TIME_CALLERS)
