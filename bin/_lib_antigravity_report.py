"""Antigravity token kernel, coverage, aggregation and report shaping.

#1144 S1, spec §6.8 (token vocabulary), §6.10 (reports, coverage, JSON) and
the U1–U4/U7/U8 operator wording (Appendix C).

* ``attempt_measures`` is the ONE token kernel: native lanes, presence, the
  verified-relation rule and Total Tokens. Reports, analytics, share, Cache
  Report, explain and the projector all call it; none re-derives a lane.
* ``antigravity_coverage`` is the ONE coverage result: it applies the §6.0
  admission rule and the §6.10 incompleteness list inside the read snapshot
  its caller hands it, and decides the output state and both completeness
  keys. It never syncs, opens another connection or writes the witness log.
* Cost comes only from ``_lib_pricing.price_antigravity_attempt``.

Everything else here is presentation: buckets, the U1 tables, the footer in
its §6.10 order, and the JSON envelope (``schemaVersion: 1``).
"""
import dataclasses
import datetime as dt
from collections import Counter

import _lib_antigravity_wire as wire
import _lib_pricing


#: The verified-relation list (§6.8). It is `_lib_pricing`'s own list object,
#: because a pricing pack carries it (#1185): read it live, never copy it.
ANTIGRAVITY_VERIFIED_RELATION_MODELS = (
    _lib_pricing.ANTIGRAVITY_VERIFIED_RELATION_MODELS)
#: The revision of the §6.4 supported-vector rule this kernel implements;
#: part of ``antigravity_accounting_identity``.
SUPPORTED_VECTOR_RULE_REVISION = 1

PRICE_BASIS = "api-equivalent-list-price"
UNRESOLVED_MODEL_LABEL = "(unresolved)"

#: JSON lane keys, in ``wire.LANES`` order (U1).
LANE_KEYS = ("inputTokens", "outputTokens", "cacheCreationTokens",
             "cacheReadTokens", "thinkingTokens", "visibleOutputTokens")
_IN, _OUT, _CW, _CR, _THINK, _VIS = range(6)
_PRICED_LANE_BITS = (wire.LANE_BITS["input_tokens"] | wire.LANE_BITS["output_tokens"]
                     | wire.LANE_BITS["cache_write_tokens"]
                     | wire.LANE_BITS["cache_read_tokens"])

# ── Appendix C strings (verbatim; Q1/Q2 rows are *pending*) ───────────────
LOWER_BOUND_LINE = ("Antigravity totals count only calls retained locally"
                    " (a lower bound).")
ABSENT_LINE = ("No Antigravity data found (no Antigravity store on this"
               " machine).")
LEAF_EMPTY_LINE = "No Antigravity usage data found."
ALL_EMPTY_LINE = "No data."
PRICE_BASIS_LINE = ("Cost is a dated API-equivalent list price, not a"
                    " subscription charge.")
#: Q1 (*pending*): the reason labels the unpriced footnote names.
UNPRICED_REASON_LABELS = {
    _lib_pricing.AG_REASON_UNKNOWN: "unknown model",
    _lib_pricing.AG_REASON_NO_DATED_PRICE: "no dated price",
    _lib_pricing.AG_REASON_UNRESOLVED: "unresolved model",
    _lib_pricing.AG_REASON_THIRD_PARTY: "third-party model",
    _lib_pricing.AG_REASON_UNVERIFIED: "unverified token relation",
    _lib_pricing.AG_REASON_INCOMPLETE: "incomplete usage",
    _lib_pricing.AG_REASON_CACHE_WRITE: "cache-write price unavailable",
}

#: Observation codes that carry usage evidence but never became a counted
#: attempt: each makes its population's count incomplete (§6.5, §6.10).
UNRESOLVED_USAGE_CODES = frozenset((
    wire.CODE_MISSING_RESPONSE_ID, wire.CODE_UNDECODABLE, wire.CODE_JSONL_PARTIAL))
_UNSUPPORTED_OUTCOMES = frozenset(
    code for code, line in wire.STORE_OUTCOME_LINE.items() if line == "unsupported_format")
_IO_OUTCOMES = frozenset(
    code for code, line in wire.STORE_OUTCOME_LINE.items() if line == "io_error")
#: Every failed source probe outcome that makes coverage incomplete.
FAILED_PROBE_OUTCOMES = frozenset(wire.STORE_OUTCOME_LINE)


# ── the token kernel (§6.8) ───────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class AttemptMeasures:
    """One attempt's native measures (§6.8).

    ``lanes`` are the raw accepted counters in ``wire.LANES`` order (``None``
    = absent or withheld); ``presence`` and ``conflict`` are the persisted
    masks. ``verified`` is the relation rule; ``total_tokens`` is input +
    output + cache write + cache read with absent lanes as 0, and ``None``
    for an unverified attempt (it is excluded from Total Tokens).
    ``display_model`` is the accepted response-model string, or
    ``(unresolved)``; ``model`` is its §6.9.1 normalization (``None`` when
    unresolved)."""

    lanes: tuple
    presence: int
    conflict: int
    verified: bool
    total_tokens: "int | None"
    output_split_mismatch: bool
    model: "str | None"
    display_model: str

    def present(self, index: int) -> bool:
        return bool(self.presence & (1 << index))


def _field(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def attempt_measures(row) -> AttemptMeasures:
    """The §6.8 kernel for one attempt row (an ``AttemptRow`` or a mapping)."""
    lanes = tuple(_field(row, lane) for lane in wire.LANES)
    presence = int(_field(row, "lane_presence", 0) or 0)
    conflict = int(_field(row, "lane_conflict", 0) or 0)
    raw_model = _field(row, "model")
    model = _lib_pricing.normalize_antigravity_model(raw_model)
    verified = (
        model is not None
        and model in ANTIGRAVITY_VERIFIED_RELATION_MODELS
        and _field(row, "vector_state") == wire.VECTOR_SUPPORTED
        and not conflict & _PRICED_LANE_BITS
    )
    zeroed = tuple(int(v or 0) for v in lanes)
    total = (zeroed[_IN] + zeroed[_OUT] + zeroed[_CW] + zeroed[_CR]) if verified else None
    mismatch = verified and zeroed[_OUT] != zeroed[_THINK] + zeroed[_VIS]
    display = raw_model if raw_model else UNRESOLVED_MODEL_LABEL
    return AttemptMeasures(lanes=lanes, presence=presence, conflict=conflict,
                           verified=verified, total_tokens=total,
                           output_split_mismatch=bool(mismatch), model=model,
                           display_model=display)


# ── aggregation ───────────────────────────────────────────────────────────

@dataclasses.dataclass
class Aggregate:
    """Lane sums, Total Tokens and priced cost over a set of attempts."""

    key: str
    calls: int = 0
    lane_sums: list = dataclasses.field(default_factory=lambda: [0] * 6)
    lane_counts: list = dataclasses.field(default_factory=lambda: [0] * 6)
    total_tokens: int = 0
    verified_calls: int = 0
    cost_nano: int = 0
    priced_calls: int = 0
    unpriced_calls: int = 0
    unpriced_by_reason: Counter = dataclasses.field(default_factory=Counter)
    unpriced_models: set = dataclasses.field(default_factory=set)
    unverified_calls: int = 0
    unverified_models: set = dataclasses.field(default_factory=set)
    models: dict = dataclasses.field(default_factory=dict)
    first_utc: "str | None" = None
    last_utc: "str | None" = None
    extra: dict = dataclasses.field(default_factory=dict)

    def add(self, row, measures: AttemptMeasures, price, *, by_model: bool = True) -> None:
        self.calls += 1
        for index, value in enumerate(measures.lanes):
            if measures.present(index):
                self.lane_counts[index] += 1
                self.lane_sums[index] += int(value or 0)
        if measures.verified:
            self.verified_calls += 1
            self.total_tokens += measures.total_tokens
        else:
            self.unverified_calls += 1
            self.unverified_models.add(measures.display_model)
        if price.nano_usd is not None:
            self.priced_calls += 1
            self.cost_nano += price.nano_usd
        else:
            self.unpriced_calls += 1
            self.unpriced_by_reason[price.reason] += 1
            self.unpriced_models.add(measures.display_model)
        stamp = _field(row, "timestamp_utc")
        if stamp:
            if self.first_utc is None or stamp < self.first_utc:
                self.first_utc = stamp
            if self.last_utc is None or stamp > self.last_utc:
                self.last_utc = stamp
        if by_model:
            child = self.models.get(measures.display_model)
            if child is None:
                child = self.models[measures.display_model] = Aggregate(
                    key=measures.display_model)
            child.add(row, measures, price, by_model=False)

    @property
    def cost_usd(self) -> "float | None":
        """The priced part in USD, ``None`` when nothing is priced (U4)."""
        return None if self.priced_calls == 0 else self.cost_nano / 1_000_000_000

    def lane_value(self, index: int) -> "int | None":
        return self.lane_sums[index] if self.lane_counts[index] else None


def merged(key: str, parts) -> Aggregate:
    """One aggregate over the calls of ``parts``, which share none."""
    out = Aggregate(key=key)
    for part in parts:
        for name in ("calls", "total_tokens", "verified_calls", "cost_nano",
                     "priced_calls", "unpriced_calls", "unverified_calls"):
            setattr(out, name, getattr(out, name) + getattr(part, name))
        for name in ("lane_sums", "lane_counts"):
            setattr(out, name, [a + b for a, b in zip(getattr(out, name),
                                                      getattr(part, name))])
        out.unpriced_by_reason.update(part.unpriced_by_reason)
        out.unpriced_models |= part.unpriced_models
        out.unverified_models |= part.unverified_models
        out.first_utc = min(filter(None, (out.first_utc, part.first_utc)), default=None)
        out.last_utc = max(filter(None, (out.last_utc, part.last_utc)), default=None)
        for name, child in part.models.items():
            known = out.models.get(name)
            out.models[name] = merged(name, [known, child] if known else [child])
    return out


def measure_attempts(attempts):
    """``[(row, measures, price)]`` through the one kernel and one pricer."""
    return [(row, attempt_measures(row), _lib_pricing.price_antigravity_attempt(row))
            for row in attempts]


def _instant(stamp: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def bucket_key(stamp: str, kind: str, tz, week_start_idx: int = 0) -> str:
    """The display-zone bucket of one attempt time (§6.10): a calendar day,
    a calendar month, or a calendar week starting on ``week_start_idx``."""
    local = _instant(stamp).astimezone(tz) if tz is not None else _instant(stamp).astimezone()
    day = local.date()
    if kind == "monthly":
        return f"{day.year:04d}-{day.month:02d}"
    if kind == "weekly":
        day = day - dt.timedelta(days=(day.weekday() - week_start_idx) % 7)
    return day.isoformat()


def aggregate_buckets(measured, kind: str, tz, week_start_idx: int = 0):
    """``(rows ascending, totals)`` for the daily, weekly or monthly leaf."""
    rows: "dict[str, Aggregate]" = {}
    totals = Aggregate(key="Total")
    for row, measures, price in measured:
        key = bucket_key(_field(row, "timestamp_utc"), kind, tz, week_start_idx)
        rows.setdefault(key, Aggregate(key=key)).add(row, measures, price)
        totals.add(row, measures, price)
    return [rows[k] for k in sorted(rows)], totals


def aggregate_sessions(measured, conversations: "dict | None" = None):
    """``(rows ascending by last activity, totals)``: one row per
    conversation key (a child conversation is its own row)."""
    conversations = conversations or {}
    rows: "dict[str, Aggregate]" = {}
    totals = Aggregate(key="Total")
    for row, measures, price in measured:
        key = _field(row, "conversation_key")
        agg = rows.get(key)
        if agg is None:
            meta = conversations.get(key, {})
            agg = rows[key] = Aggregate(key=key, extra={
                "sessionId": _field(row, "native_conversation_id"),
                "conversationKey": key,
                "projectPath": meta.get("projectPath"),
                "parentSessionId": meta.get("parentSessionId"),
            })
        agg.add(row, measures, price)
        totals.add(row, measures, price)
    ordered = sorted(rows.values(), key=lambda a: (a.last_utc or "", a.key))
    return ordered, totals


# ── coverage (§6.0, §6.10) ────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class CoverageResult:
    """The one coverage result for a selection and window (§6.10).

    ``state`` is ``absent``, ``empty``, ``ok``, ``partial`` or
    ``unavailable``. ``coverage_complete`` is the §6.10 incompleteness list;
    ``cost_complete`` / ``total_tokens_complete`` add the in-range unpriced
    and unverified attempts. ``as_json()`` is the §6.10 ``coverage`` object."""

    state: str
    cost_complete: bool
    total_tokens_complete: bool
    coverage_complete: bool
    warnings: tuple = ()
    stores: dict = dataclasses.field(default_factory=dict)
    observations: dict = dataclasses.field(default_factory=dict)
    undated_observations: dict = dataclasses.field(default_factory=dict)
    retained_without_source: int = 0
    lineage_warnings: tuple = ()
    ledger_loss: object = None
    last_sync_utc: "str | None" = None
    unresolved_calls: int = 0
    loss_line_applies: bool = False
    unavailable_reason: "str | None" = None

    @property
    def status(self) -> str:
        """The JSON ``status``: ``empty`` for absent and empty, ``ok`` for
        ok and partial, ``unavailable``."""
        if self.state in ("absent", "empty"):
            return "empty"
        if self.state == "unavailable":
            return "unavailable"
        return "ok"

    def as_json(self) -> dict:
        loss = self.ledger_loss
        return {
            "lowerBound": True,
            "stores": dict(self.stores),
            "observations": dict(sorted(self.observations.items())),
            "undatedObservations": dict(sorted(self.undated_observations.items())),
            "retainedWithoutSource": self.retained_without_source,
            "lineageWarnings": [dict(w) for w in self.lineage_warnings],
            "ledgerLoss": (loss.as_json() if loss is not None
                           else {"state": "none", "lostCalls": 0, "beforeDate": None}),
            "priceBasis": PRICE_BASIS,
            "pricingSnapshotDate": _lib_pricing.ANTIGRAVITY_PRICING_SNAPSHOT_DATE,
            "lastSyncUtc": self.last_sync_utc,
            "warnings": list(self.warnings),
        }

    @classmethod
    def unavailable(cls, reason: str) -> "CoverageResult":
        return cls(state="unavailable", cost_complete=False,
                   total_tokens_complete=False, coverage_complete=False,
                   warnings=("antigravity_unavailable",),
                   stores=_empty_stores(), unavailable_reason=reason)


def _empty_stores() -> dict:
    return {"discovered": 0, "read": 0, "skippedUnchanged": 0, "unreadable": {},
            "unsupported": {}, "notReached": 0, "unstable": 0, "changedDuringSync": 0}


def _in_marks(values) -> str:
    return ",".join("?" * len(values))


def _stores_from_outcomes(outcomes: dict, root_unreadable: int, *,
                          discovered: int, read: int, unchanged: int) -> dict:
    stores = _empty_stores()
    stores.update(discovered=discovered, read=read, skippedUnchanged=unchanged)
    for code, count in sorted(outcomes.items()):
        if not count:
            continue
        if code in _UNSUPPORTED_OUTCOMES:
            stores["unsupported"][code] = stores["unsupported"].get(code, 0) + count
        elif code in _IO_OUTCOMES:
            stores["unreadable"][code] = stores["unreadable"].get(code, 0) + count
        elif code in (wire.STORE_NOT_REACHED, wire.STORE_ENDPOINT_UNAVAILABLE):
            stores["notReached"] += count
        elif code == wire.STORE_UNSTABLE_COPY:
            stores["unstable"] += count
        elif code == wire.STORE_CHANGED_DURING_SYNC:
            stores["changedDuringSync"] += count
    if root_unreadable:
        stores["unreadable"][wire.STORE_UNREADABLE] = (
            stores["unreadable"].get(wire.STORE_UNREADABLE, 0) + root_unreadable)
    return stores


def _in_window(stamp, start, end) -> bool:
    if stamp is None:
        return False
    return ((start is None or stamp >= start) and (end is None or stamp <= end))


def antigravity_coverage(conn, selection, window, *, sync=None, offline: bool = False,
                         app_dir=None, attempts=None, discovery=None,
                         live_absence: "bool | None" = None) -> CoverageResult:
    """Decide the output state and completeness for ``selection`` over
    ``window`` (``(start, end)`` datetimes, either ``None``), reading only
    ``conn``'s current snapshot (§6.0, §6.10).

    ``sync`` is this run's ``AntigravitySyncResult`` (its store counts are
    reported); without one the counts come from each selected source's last
    recorded probe outcome. ``offline`` marks a read that skipped the sync.
    ``attempts`` are the in-range attempts already read in the same snapshot
    (read here otherwise). The witness log is read, never written.

    ``discovery`` is the discovery ``selection`` was resolved from. With no
    receipt, the selection is still certified ``absent`` when the live §6.2
    root check (``roots_absent_now``) finds every selected root absent,
    nothing is retained in its lineages or roots and the loss state is
    ``none`` or ``recovered``. That check runs when ``live_absence`` is true,
    which by default is exactly when the read is not ``offline`` (§6.10: an
    offline read with no receipt is never a healthy absent); ``explain``,
    which never syncs, asks for it explicitly."""
    import _cctally_antigravity_ingest as ingest
    if app_dir is None:
        import _cctally_core
        app_dir = _cctally_core.APP_DIR
    start, end = window if window is not None else (None, None)
    start_s, end_s = ingest.format_bound(start), ingest.format_bound(end)
    if attempts is None:
        attempts = ingest.read_attempts(conn, selection, start, end)
    roots = list(selection.root_paths)
    lineages = list(selection.lineage_keys)

    root_rows = []
    source_rows = []
    observation_rows = []
    for chunk in ingest._chunks(roots):
        marks = _in_marks(chunk)
        root_rows.extend(conn.execute(
            "SELECT root_path, last_outcome, store_count FROM antigravity_roots"
            " WHERE root_path IN (" + marks + ")", chunk).fetchall())
        source_rows.extend(conn.execute(
            "SELECT source_id, last_probe_outcome, present FROM antigravity_sources"
            " WHERE root_path IN (" + marks + ")", chunk).fetchall())
        observation_rows.extend(conn.execute(
            "SELECT o.code, o.timestamp_utc FROM antigravity_observations o"
            " JOIN antigravity_sources s ON s.source_id = o.source_id"
            " JOIN antigravity_image_members m ON m.source_id = s.source_id"
            "  AND m.image_seq = s.current_image_seq AND m.observation_id = o.id"
            " WHERE s.root_path IN (" + marks + ") AND s.present = 1"
            " AND o.code <> ?", (*chunk, wire.CODE_REPLICA)).fetchall())
    retained_calls = unresolved_time = 0
    for chunk in ingest._chunks(lineages):
        marks = _in_marks(chunk)
        retained_calls += conn.execute(
            "SELECT COUNT(*) FROM antigravity_attempts WHERE lineage_root_key IN ("
            + marks + ")", chunk).fetchone()[0]
        unresolved_time += conn.execute(
            "SELECT COUNT(*) FROM antigravity_attempts WHERE lineage_root_key IN ("
            + marks + ") AND time_state <> 'resolved'", chunk).fetchone()[0]
    admission = ingest.admission(conn, selection)
    loss = ingest.witness_state(conn, app_dir)
    row = conn.execute(
        "SELECT MAX(finished_utc) FROM antigravity_walks WHERE selection_digest = ?",
        (selection.digest,)).fetchone()
    last_sync = row[0] if row else None

    # Store counts: this run's sync, or each source's last probe outcome.
    root_unreadable = sum(1 for _p, outcome, _n in root_rows
                          if outcome == wire.STORE_UNREADABLE)
    if sync is not None:
        stores = _stores_from_outcomes(
            dict(sync.outcomes), root_unreadable, discovered=sync.stores_discovered,
            read=sync.stores_read, unchanged=sync.unchanged)
    else:
        probes = Counter(outcome for _sid, outcome, _present in source_rows if outcome)
        stores = _stores_from_outcomes(
            dict(probes), root_unreadable,
            discovered=sum(1 for _s, _o, present in source_rows if present),
            read=0, unchanged=0)
    if offline and admission.receipt is None:
        # §6.10: an offline read without a receipt counts its selected roots
        # as not reached, so it is never shown as a healthy absent.
        stores["notReached"] += len(roots)

    observations: Counter = Counter()
    undated: Counter = Counter()
    unresolved_obs = 0
    for code, stamp in observation_rows:
        if stamp is None:
            undated[code] += 1
            if code in UNRESOLVED_USAGE_CODES:
                unresolved_obs += 1
        elif _in_window(stamp, start_s, end_s):
            observations[code] += 1
            if code in UNRESOLVED_USAGE_CODES:
                unresolved_obs += 1

    measured = measure_attempts(attempts)
    unpriced = sum(1 for _r, _m, p in measured if p.nano_usd is None)
    unverified = sum(1 for _r, m, _p in measured if not m.verified)
    conflicting = sum(1 for r, _m, _p in measured if int(_field(r, "conflict", 0) or 0))
    mismatched = sum(1 for _r, m, _p in measured if m.output_split_mismatch)
    if conflicting:
        observations["conflicting_attempt"] += conflicting
    if mismatched:
        observations["output_split_mismatch"] += mismatched
    retained_only = sum(1 for r in attempts if not _field(r, "current_support", True))

    loss_applies = False
    if loss.state == "lost":
        before = loss.before_date
        loss_applies = start_s is None or before is None or start_s < before

    warnings = []
    failed_roots = root_unreadable > 0
    failed_sources = any(outcome in FAILED_PROBE_OUTCOMES
                         for _sid, outcome, _present in source_rows)
    if not admission.certified:
        warnings.append(f"coverage_{admission.reason}")
    if failed_roots or failed_sources:
        warnings.append("stores_incomplete")
    if unresolved_obs:
        warnings.append("unresolved_observations")
    if unresolved_time:
        warnings.append("unresolved_timestamps")
    if loss.state == "unknown":
        warnings.append("ledger_loss_unknown")
    elif loss_applies:
        warnings.append("ledger_loss")
    if selection.lineage_warnings:
        warnings.append("lineage_ambiguous")
    complete = not (
        not admission.certified or failed_roots or failed_sources or unresolved_obs
        or unresolved_time or loss.state == "unknown" or loss_applies)

    root_states = {path: (outcome, count) for path, outcome, count in root_rows}
    nothing_retained = (retained_calls == 0 and not source_rows
                        and not observation_rows
                        and loss.state in ("none", "recovered"))
    absent = (
        admission.certified and bool(roots)
        and all(path in root_states for path in roots)
        and all(state[0] == ingest.OUTCOME_ABSENT
                or (state[0] == ingest.OUTCOME_OK and not state[1])
                for state in root_states.values())
        and nothing_retained
    )
    if live_absence is None:
        live_absence = not offline
    if (not absent and live_absence and admission.receipt is None
            and discovery is not None and nothing_retained
            and ingest.selection_digest(discovery) == selection.digest
            and ingest.roots_absent_now(discovery)):
        # §6.10 amendment (#1144 S1 I10): a selection never walked (a
        # contended read-path sync, an unsynced explain) whose roots are all
        # absent on disk right now is absent, not empty-and-incomplete.
        absent = True
    if absent:
        return CoverageResult(
            state="absent", cost_complete=True, total_tokens_complete=True,
            coverage_complete=True, warnings=("antigravity_store_absent",),
            stores=stores, observations={}, undated_observations={},
            retained_without_source=0, lineage_warnings=selection.lineage_warnings,
            ledger_loss=loss, last_sync_utc=last_sync)
    cost_complete = complete and unpriced == 0
    tokens_complete = complete and unverified == 0
    if not attempts:
        state = "empty"
    elif cost_complete and tokens_complete:
        state = "ok"
    else:
        state = "partial"
    return CoverageResult(
        state=state, cost_complete=cost_complete, total_tokens_complete=tokens_complete,
        coverage_complete=complete, warnings=tuple(warnings), stores=stores,
        observations=dict(observations), undated_observations=dict(undated),
        retained_without_source=retained_only,
        lineage_warnings=selection.lineage_warnings, ledger_loss=loss,
        last_sync_utc=last_sync, unresolved_calls=unresolved_obs + unresolved_time,
        loss_line_applies=loss_applies)


# ── footer (§6.10 order) ──────────────────────────────────────────────────

def _models_text(models, model_label=None) -> str:
    names = (model_label(m) for m in models) if model_label else models
    return ", ".join(sorted(dict.fromkeys(names)))


def unpriced_line(totals: Aggregate, model_label=None) -> "str | None":
    """The U7(a) unpriced footnote, naming its reasons (Q1, *pending*).
    ``model_label`` maps a model to its displayed name (share aliasing)."""
    if not totals.unpriced_calls:
        return None
    reasons = ", ".join(
        UNPRICED_REASON_LABELS.get(reason, reason)
        for reason in _lib_pricing.ANTIGRAVITY_UNPRICED_REASONS
        if totals.unpriced_by_reason.get(reason))
    return (f"* {totals.unpriced_calls} calls"
            f" ({_models_text(totals.unpriced_models, model_label)})"
            f" could not be priced ({reasons}) and are excluded from Cost.")


def unverified_line(totals: Aggregate, model_label=None) -> "str | None":
    """The unverified-relation footnote (§6.10), ``model_label`` as above."""
    if not totals.unverified_calls:
        return None
    return (f"{totals.unverified_calls} calls"
            f" ({_models_text(totals.unverified_models, model_label)}) have unverified"
            " token relations and are excluded from Total Tokens.")


def _display_date(stamp: str, tz) -> str:
    instant = _instant(stamp)
    local = instant.astimezone(tz) if tz is not None else instant.astimezone()
    return local.date().isoformat()


def store_lines(coverage: CoverageResult) -> "list[str]":
    """The applicable store lines in §6.10 order (U7(a) changed or not
    reached, U7(a) unsupported format, U8(a) permission or I/O): the footer's
    lines 4-6 and the lines ``cache-sync`` prints after its summary (§6.7)."""
    lines = []
    stores = coverage.stores or _empty_stores()
    changed = stores["notReached"] + stores["unstable"] + stores["changedDuringSync"]
    if changed:
        lines.append(f"{changed} stores changed while being read or were not reached;"
                     " their last accepted totals are shown.")
    unsupported = sum(stores["unsupported"].values())
    if unsupported:
        lines.append(f"{unsupported} stores could not be read (unsupported format)"
                     " and are not counted.")
    unreadable = sum(stores["unreadable"].values())
    if unreadable:
        lines.append(f"{unreadable} stores could not be read (permission or I/O error)"
                     " and are not counted.")
    return lines


def footer_lines(coverage: CoverageResult, totals: Aggregate, *, tz=None,
                 model_label=None) -> "list[str]":
    """The terminal footer in the §6.10 order, each line only when it
    applies; the U3 lower-bound line is always last. ``tz`` renders the
    lost-history date in the display zone; ``model_label`` maps a model to
    its displayed name (a share artifact's ``Model N`` aliases)."""
    lines = []
    line = unpriced_line(totals, model_label)
    if line:
        lines.append(line)
    line = unverified_line(totals, model_label)
    if line:
        lines.append(line)
    if coverage.unresolved_calls:
        lines.append(f"{coverage.unresolved_calls} calls lack the identity or time"
                     " needed to count them and are excluded.")
    lines.extend(store_lines(coverage))
    loss = coverage.ledger_loss
    if coverage.loss_line_applies and loss is not None and loss.before_date:
        lines.append("Some Antigravity calls recorded before"
                     f" {_display_date(loss.before_date, tz)} were lost with an earlier"
                     " cache.db and are not counted.")
    lines.append(LOWER_BOUND_LINE)
    return lines


def share_notes(coverage: CoverageResult, totals: "Aggregate | None", *, tz=None,
                model_label=None) -> "tuple[str, ...]":
    """Share notes (§6.13): the applicable footer lines with the U3 line,
    then the U7(b) price-basis line. An absent leg carries its absent line.
    ``model_label`` must be the artifact's model aliasing, so a note never
    names a model its table hides."""
    if coverage.state == "absent":
        return (ABSENT_LINE, PRICE_BASIS_LINE)
    return tuple(footer_lines(coverage, totals or Aggregate(key="Total"), tz=tz,
                              model_label=model_label)) + (PRICE_BASIS_LINE,)


# ── cells and JSON ────────────────────────────────────────────────────────

def lane_cell(agg: Aggregate, index: int) -> str:
    """``—`` when no attempt in the row presents the lane; a measured zero
    renders ``0`` (§6.8 three display states)."""
    import _lib_fmt
    value = agg.lane_value(index)
    return "—" if value is None else _lib_fmt._fmt_num(value)


def total_tokens_cell(agg: Aggregate) -> str:
    import _lib_fmt
    return "—" if agg.verified_calls == 0 else _lib_fmt._fmt_num(agg.total_tokens)


def cost_cell(agg: Aggregate) -> str:
    """U4: the priced part with a trailing ``*`` when any attempt in the row
    is unpriced, ``—`` when none is priced."""
    if agg.priced_calls == 0:
        return "—"
    return f"${agg.cost_usd:,.2f}" + ("*" if agg.unpriced_calls else "")


def _first_reason(agg: Aggregate) -> "str | None":
    for reason in _lib_pricing.ANTIGRAVITY_UNPRICED_REASONS:
        if agg.unpriced_by_reason.get(reason):
            return reason
    return None


def _lane_json(agg: Aggregate) -> dict:
    return {key: agg.lane_value(index) for index, key in enumerate(LANE_KEYS)}


def aggregate_json(agg: Aggregate, coverage: CoverageResult) -> dict:
    """The keys every row and the totals carry (U1, U4, §6.10)."""
    body = {"calls": agg.calls}
    body.update(_lane_json(agg))
    body["totalTokens"] = agg.total_tokens if agg.verified_calls else (
        0 if agg.calls == 0 else None)
    body["costUSD"] = agg.cost_usd
    body["pricedCalls"] = agg.priced_calls
    body["unpricedCalls"] = agg.unpriced_calls
    body["unpricedByReason"] = dict(sorted(agg.unpriced_by_reason.items()))
    body["unpricedModels"] = sorted(agg.unpriced_models)
    body["costComplete"] = coverage.coverage_complete and agg.unpriced_calls == 0
    body["totalTokensComplete"] = (coverage.coverage_complete
                                   and agg.unverified_calls == 0)
    if coverage.state == "unavailable":
        body["costComplete"] = body["totalTokensComplete"] = False
    body["lanePresence"] = {key: agg.lane_counts[index]
                            for index, key in enumerate(LANE_KEYS)}
    models = {}
    for name in sorted(agg.models):
        child = agg.models[name]
        entry = {"calls": child.calls}
        entry.update(_lane_json(child))
        entry["costUSD"] = child.cost_usd
        entry["unpricedReason"] = _first_reason(child)
        models[name] = entry
    body["models"] = models
    return body


PERIOD_KEYS = {"daily": ("daily", "date"), "weekly": ("weekly", "week"),
               "monthly": ("monthly", "month"), "session": ("sessions", None)}


def report_json(kind: str, rows, totals: Aggregate, coverage: CoverageResult) -> dict:
    """The §6.10 leaf envelope (stamp it with ``stamp_schema_version``)."""
    list_key, period = PERIOD_KEYS[kind]
    out_rows = []
    for agg in rows:
        if period is None:
            entry = {
                "sessionId": agg.extra.get("sessionId"),
                "conversationKey": agg.extra.get("conversationKey"),
                "projectPath": agg.extra.get("projectPath"),
                "lastActivity": agg.last_utc,
                "parentSessionId": agg.extra.get("parentSessionId"),
            }
        else:
            entry = {period: agg.key, "period": period}
        entry.update(aggregate_json(agg, coverage))
        out_rows.append(entry)
    return {
        "status": coverage.status,
        list_key: out_rows,
        "totals": aggregate_json(totals, coverage),
        "coverage": coverage.as_json(),
    }


# ── terminal tables (U1) ──────────────────────────────────────────────────

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


#: The row of usage outside every quota week (#1267).
NO_WEEK = "No week"


def bucket_display(bucket: str, kind: str) -> str:
    """Wide-table bucket cell, as the Codex leaves draw it. Two quota weeks
    of one day carry their times after the date."""
    if bucket == NO_WEEK:
        return bucket
    date, _, time = bucket.partition(" ")
    parts = date.split("-")
    if kind == "monthly":
        return f"{_MONTHS[int(parts[1]) - 1]}\n{parts[0]}"
    return f"{_MONTHS[int(parts[1]) - 1]} {int(parts[2]):02d},\n{parts[0]} {time}".rstrip()


def _models_cell(agg: Aggregate) -> str:
    return "\n".join(f"- {name}" for name in sorted(agg.models))


def _lane_cells(agg: Aggregate) -> list:
    return [lane_cell(agg, _IN), lane_cell(agg, _OUT), lane_cell(agg, _CW),
            lane_cell(agg, _CR), total_tokens_cell(agg), cost_cell(agg)]


def quota_cells(percent, rate) -> "list[str]":
    """``Used %`` and ``$/1%`` in the formats of `cctally weekly`."""
    return ["—" if percent is None else f"{percent:.1f}%",
            "—" if rate is None else f"{rate:.3f}"]


def render_bucket_table(rows, totals: Aggregate, *, kind: str, title: "str | None",
                        breakdown: bool = False, force_compact: bool = False,
                        quota_columns=None) -> str:
    """``quota_columns`` (#1267) is one ``(percent, rate)`` per row, for two
    more columns at the end."""
    first = {"daily": "Date", "weekly": "Week", "monthly": "Month"}[kind]
    headers = [first, "Models", "Input", "Output", "Cache Create", "Cache Read",
               "Total Tokens", "Cost (USD)"]
    aligns = ["left", "left"] + ["right"] * 6
    blank = []
    if quota_columns is not None:
        headers += ["Used %", "$/1%"]
        aligns += ["right"] * 2
        blank = quota_cells(None, None)
    body = []
    for index, agg in enumerate(rows):
        body.append(("data", [bucket_display(agg.key, kind), _models_cell(agg)]
                     + _lane_cells(agg)
                     + (quota_cells(*quota_columns[index]) if blank else []), agg.key))
        if breakdown:
            for name in sorted(agg.models):
                child = agg.models[name]
                body.append(("breakdown", [name, ""] + _lane_cells(child) + blank, None))
    footer = ["Total", ""] + _lane_cells(totals) + blank
    return render_box_table(headers, aligns, body, footer, title=title,
                            force_compact=force_compact, kind=kind)


def top_sessions(rows, top_n: int) -> "tuple[list[Aggregate], Aggregate]":
    """``(rows, totals)`` of the ``top_n`` most expensive sessions (#1278),
    the ones without a priced call last; equal ones keep their order."""
    ranked = sorted(rows, key=lambda a: (a.priced_calls == 0, -a.cost_nano))[:top_n]
    return ranked, merged("Total", ranked)


def render_session_table(rows, totals: Aggregate, *, title: str, tz=None,
                         force_compact: bool = False, breakdown: bool = False) -> str:
    headers = ["Date", "Directory", "Session", "Models", "Input", "Output",
               "Cache Create", "Cache Read", "Total Tokens", "Cost (USD)",
               "Last Activity"]
    aligns = ["left"] * 4 + ["right"] * 6 + ["left"]
    body = []
    for agg in rows:
        last = _instant(agg.last_utc)
        local = last.astimezone(tz) if tz is not None else last.astimezone()
        hour = local.hour % 12 or 12
        ampm = "a.m." if local.hour < 12 else "p.m."
        session = agg.extra.get("sessionId") or ""
        tail = session.split("-")[-1][-4:] if "-" in session else session[-4:]
        cells = [
            f"{_MONTHS[local.month - 1]} {local.day:02d},\n{local.year}",
            agg.extra.get("projectPath") or "",
            f"…{tail}…" if session else "",
            _models_cell(agg),
        ] + _lane_cells(agg) + [
            f"{local.year}-{local.month:02d}-{local.day:02d}\n{hour}:{local.minute:02d}"
            f"\n{ampm}"]
        body.append(("data", cells, None))
        if breakdown:
            for name in sorted(agg.models):
                body.append(("breakdown", [name, "", "", ""]
                             + _lane_cells(agg.models[name]) + [""], None))
    footer = ["Total", "", "", ""] + _lane_cells(totals) + [""]
    return render_box_table(headers, aligns, body, footer, title=title,
                            force_compact=force_compact, kind="session")


def _compact_bucket(text: str, kind: str) -> str:
    if kind == "monthly":
        return text
    return text


def title_banner(title: str) -> "list[str]":
    """The box above a report's table."""
    import _lib_fmt
    color = _lib_fmt._supports_color_stdout()
    tl, tr, bl, br, h, v = (("╭", "╮", "╰", "╯", "─", "│")
                            if _lib_fmt._supports_unicode_stdout()
                            else ("+", "+", "+", "+", "-", "|"))
    inner = max(len(title) + 4, 60)
    return [_lib_fmt._style_ansi(line, "90", color) for line in (
        " " + tl + h * inner + tr,
        " " + v + " " * inner + v,
        " " + v + "  " + title + " " * (inner - len(title) - 2) + v,
        " " + v + " " * inner + v,
        " " + bl + h * inner + br)]


def render_box_table(headers, aligns, body, footer, *, title: "str | None",
                     force_compact: bool = False, kind: str = "daily") -> str:
    """The Codex-leaf table frame (banner, box drawing, a separator between
    every row) for Antigravity's U1 columns. Without a ``title`` there is no
    banner."""
    import os
    import _lib_fmt
    color = _lib_fmt._supports_color_stdout()
    unicode_ok = _lib_fmt._supports_unicode_stdout()

    def dim(s):
        return _lib_fmt._style_ansi(s, "90", color)

    def cyan(s):
        return _lib_fmt._style_ansi(s, "36", color)

    def yellow(s):
        return _lib_fmt._style_ansi(s, "33", color)

    ncols = len(headers)
    rows = [(cells, rt) for rt, cells, _key in body] + [(footer, "footer")]

    def width_of(text):
        return max((len(line) for line in text.split("\n")), default=0) if text else 0

    content = [len(h) for h in headers]
    for cells, _rt in rows:
        for i, text in enumerate(cells):
            content[i] = max(content[i], width_of(text))
    widths = [max(c + 3, 11) if aligns[i] == "right" else
              (max(c + 2, 15) if headers[i] == "Models" else max(c + 2, 10))
              for i, c in enumerate(content)]
    try:
        term = os.get_terminal_size().columns
    except (OSError, ValueError):
        term = int(os.environ.get("COLUMNS", "120"))
    overhead = 3 * ncols + 1
    compact = force_compact or sum(widths) + overhead > term
    if compact:
        available = term - overhead
        scale = available / sum(widths) if sum(widths) else 1.0
        widths = [max(int(w * scale), 10 if aligns[i] == "right" or i == 0 else 8)
                  for i, w in enumerate(widths)]
        if kind == "session":
            widths = _lib_fmt.widen_model_column(
                widths, aligns, [cells[0] for cells, rt in rows if rt == "breakdown"],
                floor=8)
        shown_headers = [h.replace(" ", "\n") for h in headers]
    else:
        shown_headers = list(headers)
    if unicode_ok:
        tl, tr, bl, br, h, v = "┌", "┐", "└", "┘", "─", "│"
        td, tu, tlft, trgt, cross = "┬", "┴", "┤", "├", "┼"
        ell = "…"
    else:
        tl = tr = bl = br = td = tu = tlft = trgt = cross = "+"
        h, v, ell = "-", "|", "..."

    def border(left, mid, right):
        parts = [left]
        for i, w in enumerate(widths):
            parts.append(h * (w + 2))
            parts.append(mid if i < ncols - 1 else right)
        return dim("".join(parts))

    def fit(line, w):
        return line if len(line) <= w else line[:max(0, w - len(ell))] + ell

    def draw(cells, style=None, header=False):
        split = [(c.split("\n") if c else [""]) for c in cells]
        height = max(len(s) for s in split)
        out = []
        for li in range(height):
            parts = [dim(v)]
            for i, lines in enumerate(split):
                text = fit(lines[li] if li < len(lines) else "", widths[i])
                padded = text.rjust(widths[i]) if aligns[i] == "right" else text.ljust(widths[i])
                if header:
                    padded = cyan(padded)
                elif style is not None and (i != 1 or style is not yellow):
                    padded = style(padded) if text else padded
                parts.append(f" {padded} ")
                parts.append(dim(v))
            out.append("".join(parts))
        return out

    lines = [] if title is None else [*title_banner(title), ""]
    lines.append(border(tl, td, tr))
    lines.extend(draw(shown_headers, header=True))
    lines.append(border(trgt, cross, tlft))
    sep = border(trgt, cross, tlft)
    for index, (cells, rt) in enumerate(rows):
        style = yellow if rt == "footer" else (dim if rt == "breakdown" else None)
        lines.extend(draw(cells, style=style))
        if index < len(rows) - 1:
            lines.append(sep)
    lines.append(border(bl, tu, br))
    return "\n".join(lines)
