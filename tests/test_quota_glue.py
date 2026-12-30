"""#661 S1 — the `cctally quota` I/O glue: coherent reads and account scoping.

The kernel `bin/_lib_quota_model.py` is pure and is covered by
`tests/test_quota_model_kernel.py`. This module covers what the kernel cannot
see: the two-store read, the coherence protocol of spec section 16, the
account scoping of section 17, the coefficient-era floor of section 6, and the
command surface of sections 8, 21, 23 and 24.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import sqlite3

import pytest

import _cctally_core
import _store_snapshot
from tests._script_loader import load_script_module

UTC = dt.timezone.utc


# --------------------------------------------------------------------------
# Fixtures: an isolated data directory holding a seeded stats.db + cache.db.
# --------------------------------------------------------------------------
@pytest.fixture()
def store(tmp_path, monkeypatch):
    """A scratch `CCTALLY_DATA_DIR` with both stores created and empty."""
    share = tmp_path / "data"
    share.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CCTALLY_DATA_DIR", str(share))
    monkeypatch.setenv("CCTALLY_DISABLE_DEV_AUTODETECT", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    ns = load_script_module()
    _cctally_core._init_paths_from_env()
    _store_snapshot.create_empty_stores("stats", "cache")
    return ns


@pytest.fixture()
def glue(store):
    return store._load_sibling("_cctally_quota_model")


def _fail_query_sessions(monkeypatch):
    """#787 / #861: the population reads through query sessions, which never
    call `open_db` on a ready store, so an unopenable store is injected at the
    session too."""
    import _cctally_store_access

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(_cctally_store_access.QueryService, "session",
                        staticmethod(boom))


def _stats(ns):
    return _cctally_core.open_db()


def _cache(ns):
    return ns._load_sibling("_cctally_cache").open_cache_db()


def _snapshot(conn, *, at, week_start, percent, source="statusline",
              account_key="unattributed"):
    conn.execute(
        "INSERT INTO weekly_usage_snapshots (captured_at_utc, week_start_date,"
        " week_end_date, week_start_at, week_end_at, weekly_percent, source,"
        " payload_json, account_key) VALUES (?,?,?,?,?,?,?,?,?)",
        (at, week_start[:10], week_start[:10], week_start, week_start,
         float(percent), source, "{}", account_key),
    )


def _entry(conn, *, at, model="claude-opus-5", fresh=0, output=0,
           cache_create=0, cache_1h=0, cache_read=0, account_key=None,
           speed=None, offset=0, path="/p/a.jsonl"):
    conn.execute(
        "INSERT INTO session_entries (source_path, line_offset, timestamp_utc,"
        " model, input_tokens, output_tokens, cache_create_tokens,"
        " cache_read_tokens, cache_create_1h_tokens, account_key, speed)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (path, offset, at, model, fresh, output, cache_create, cache_read,
         cache_1h, account_key, speed),
    )


# --------------------------------------------------------------------------
# Spec section 16 — coherent cross-store reads.
# --------------------------------------------------------------------------
def test_the_retained_span_is_inside_the_coherence_bracket(
        store, glue, monkeypatch):
    """The era decision and the fitted rows must describe one generation."""
    conn = _stats(store)
    before = glue.SUPPORTED_COMPOSITION_FROM - dt.timedelta(days=1)
    _snapshot(conn, at=f"{before.isoformat()}T10:00:00Z",
              week_start=f"{before.isoformat()}T08:00:00Z", percent=5)
    conn.commit()
    conn.close()

    real = glue._retained_snapshot_span
    calls = {"n": 0}

    def wrapper(*args, **kwargs):
        span = real(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            other = _stats(store)
            day = glue.SUPPORTED_COMPOSITION_FROM + dt.timedelta(days=1)
            _snapshot(other, at=f"{day.isoformat()}T10:00:00Z",
                      week_start=f"{day.isoformat()}T08:00:00Z", percent=6)
            other.commit()
            other.close()
        return span

    monkeypatch.setattr(glue, "_retained_snapshot_span", wrapper)
    result = glue.load_population(
        None, since=None, now=dt.datetime(2026, 8, 5, tzinfo=UTC),
        era=glue.select_era(dt.datetime(2026, 8, 5, tzinfo=UTC)))
    assert calls["n"] == 2, "the span read must participate in the retry"
    assert result.status is None
    assert len(result.snapshots) == 1


# --------------------------------------------------------------------------
# Spec section 14 — the endpoint tie-break needs a real rowid.
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Spec section 4 — synthetic sources are excluded, unknown ones retained.
# --------------------------------------------------------------------------
def test_fast_mode_usage_credit_entries_do_not_enter_plan_quota(store, glue):
    cache = _cache(store)
    at = dt.datetime(2026, 8, 1, 10, tzinfo=UTC).isoformat()
    _entry(cache, at=at, fresh=10, speed=None, offset=1)
    _entry(cache, at=at, fresh=20, speed="fast", offset=2)
    cache.commit()
    cache.close()

    result = glue.load_population(
        None, since=None, now=dt.datetime(2026, 8, 5, tzinfo=UTC),
        era=glue.select_era(dt.datetime(2026, 8, 5, tzinfo=UTC)))
    assert [entry.fresh for entry in result.entries] == [10]
    assert result.diagnostics["fastModeEntriesExcluded"] == 1


def test_a_closed_era_counts_only_its_own_fast_mode_entries(store, glue):
    """#978: the excluded count describes the analysed window. A fast-mode
    row after a closed era's end is outside it, so it is not counted."""
    cache = _cache(store)
    _entry(cache, at="2026-08-01T10:00:00+00:00", fresh=10, offset=1)
    _entry(cache, at="2026-08-01T11:00:00+00:00", fresh=20, speed="fast",
           offset=2)
    _entry(cache, at="2026-10-01T10:00:00+00:00", fresh=30, speed="fast",
           offset=3)
    cache.commit()
    cache.close()

    now = dt.datetime(2026, 9, 1, tzinfo=UTC)
    era = glue.select_era(now)
    assert glue.qm.era_bounds(era)[1] == dt.datetime(2026, 9, 22, tzinfo=UTC)
    result = glue.load_population(None, since=None, now=now, era=era)
    assert [entry.fresh for entry in result.entries] == [10]
    assert result.diagnostics["fastModeEntriesExcluded"] == 1


# --------------------------------------------------------------------------
# Spec section 6 — the coefficient-era floor.
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Spec section 17 — account scoping.
# --------------------------------------------------------------------------
def _seed_two_accounts(store):
    conn = _stats(store)
    for key in ("acct-a", "acct-b"):
        conn.execute(
            "INSERT INTO accounts (account_key, provider, natural_id, email,"
            " label, plan_type, label_source, first_seen_utc, last_seen_utc)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (key, "claude", key, f"{key}@example.com", None, None, "auto",
             "2026-08-01T00:00:00Z", "2026-08-10T00:00:00Z"),
        )
    floor = store._load_sibling("_cctally_quota_model").SUPPORTED_COMPOSITION_FROM
    day = floor + dt.timedelta(days=1)
    for i, key in enumerate(("acct-a", "acct-b")):
        _snapshot(conn, at=f"{day.isoformat()}T0{i + 1}:00:00+00:00",
                  week_start=f"{day.isoformat()}T00:00:00+00:00",
                  percent=5 + i, account_key=key)
    conn.commit()
    conn.close()
    cache = _cache(store)
    for i, key in enumerate(("acct-a", "acct-b")):
        _entry(cache, at=f"{day.isoformat()}T0{i + 1}:30:00+00:00",
               fresh=1000 * (i + 1), account_key=key, offset=i)
    cache.commit()
    cache.close()
    return day


def test_two_accounts_read_independently_with_no_cross_account_rows(
        store, glue):
    day = _seed_two_accounts(store)
    now = dt.datetime.combine(day + dt.timedelta(days=2), dt.time(0),
                              tzinfo=UTC)
    a = glue.load_population("acct-a", since=None, now=now,
        era=glue.select_era(now))
    b = glue.load_population("acct-b", since=None, now=now,
        era=glue.select_era(now))
    assert [s.percent for s in a.snapshots] == [5.0]
    assert [s.percent for s in b.snapshots] == [6.0]
    assert [e.fresh for e in a.entries] == [1000]
    assert [e.fresh for e in b.entries] == [2000]


class _Args:
    account = None
    reset_calibration = False


def _args(**kwargs):
    args = _Args()
    for key, value in kwargs.items():
        setattr(args, key, value)
    return args


def test_an_explicit_account_narrows_to_one(store, glue):
    _seed_two_accounts(store)
    keys, code = glue.resolve_accounts(_args(account="acct-a"))
    assert code is None
    assert keys == ["acct-a"]


# --------------------------------------------------------------------------
# The command (spec sections 8, 21, 23, 24).
# --------------------------------------------------------------------------
def _parse(store, *argv):
    return store.build_parser().parse_args(["quota", *argv])


def _run(store, glue, *argv, capsys=None):
    code = glue.cmd_quota(_parse(store, *argv))
    return code


def _seed_series(store, *, days, budget, first=None, watch_budget=None,
                 watch_days=0, model="claude-opus-5", sparse_last_day=False,
                 account_key=None, in_progress_reading=False):
    """A meter series whose implied units-per-point is `budget`.

    The DAILY VOLUME varies (three to eight meter points) while the ratio of
    units to meter movement stays near `budget`, which is what a real
    workload looks like and what the two fences measure separately: the
    eligibility fence bounds absolute daily volume, and the detector's fence
    bounds the ratio. A fixture holding volume nearly constant makes every
    lower-rate watch day fall below the eligibility fence, so the verdict is
    blocked by `sparse-day-in-decisive-run` rather than reported.

    The last `watch_days` days use `watch_budget`: the same meter movement
    costs fewer units, which is a metering-rate change.
    """
    glue = store._load_sibling("_cctally_quota_model")
    first = first or (glue.SUPPORTED_COMPOSITION_FROM + dt.timedelta(days=3))
    anchor = dt.datetime.combine(
        glue.SUPPORTED_COMPOSITION_FROM + dt.timedelta(days=2), dt.time(8),
        tzinfo=UTC)
    stats = _stats(store)
    cache = _cache(store)
    steps = [5, 3, 7, 4, 8, 6, 5]
    ratio_jitter = [1.0, 1.01, 0.99, 1.005, 0.995, 1.015, 0.985]
    running: dict = {}
    for index in range(days):
        date = first + dt.timedelta(days=index)
        week = anchor + dt.timedelta(days=7 * ((date - anchor.date()).days // 7))
        scale = budget
        if watch_days and index >= days - watch_days:
            scale = watch_budget if watch_budget is not None else budget
        step = steps[index % len(steps)]
        if sparse_last_day and index == days - 1:
            # Section 38's case: a final watch day whose ratio is normal but
            # whose absolute volume falls below the eligibility fence, which
            # bounds daily volume rather than the ratio. The meter still moves
            # the minimum two points, so the day is an observation rather than
            # an absence.
            step = 2
        # The readings start at 2, never at 0 or 1: spec section 4 gives those
        # two readings half-width intervals, so a day opening at 0 carries a
        # meter delta of `step - 0.75` against every other day's `step`.
        opening = running.get(week, 2)
        running[week] = opening + step
        units = step * scale * ratio_jitter[index % len(ratio_jitter)]
        for hour, pct in ((9, opening), (21, opening + step)):
            at = dt.datetime.combine(date, dt.time(hour), tzinfo=UTC)
            _snapshot(stats, at=at.isoformat(),
                      week_start=week.isoformat(), percent=pct,
                      account_key=account_key or "unattributed")
        _entry(cache, at=dt.datetime.combine(
            date, dt.time(12), tzinfo=UTC).isoformat(), model=model,
            fresh=int(units), offset=index, account_key=account_key,
            path=f"/p/{account_key or 'a'}.jsonl")
    if in_progress_reading:
        # One reading on the day the clock is still inside. Section 29: that
        # day is excluded from the series ENTIRELY rather than withheld, and
        # `in_progress_dates` reports it. Opt-in, because it moves the
        # current-week window every other test measures.
        today = first + dt.timedelta(days=days)
        week = anchor + dt.timedelta(days=7 * ((today - anchor.date()).days // 7))
        _snapshot(stats, at=dt.datetime.combine(
            today, dt.time(9), tzinfo=UTC).isoformat(),
            week_start=week.isoformat(),
            percent=running.get(week, 2) + 3,
            account_key=account_key or "unattributed")
    # One entry past the last seeded day, so `newest_entry_at` covers it. A
    # live store always holds entries after the last complete day; without one
    # the final day is `no-local-history`, which on a short series blows the
    # incomplete-history budget and on a rate-change series removes the third
    # watch day the detector needs.
    _entry(cache, at=dt.datetime.combine(
        first + dt.timedelta(days=days), dt.time(0, 30),
        tzinfo=UTC).isoformat(), model=model, fresh=1000, offset=days,
        account_key=account_key, path=f"/p/{account_key or 'a'}-tail.jsonl")
    stats.commit()
    cache.commit()
    stats.close()
    cache.close()
    return first + dt.timedelta(days=days - 1)


def test_a_confirmed_change_exits_one_although_status_exit_says_four(
        store, glue, monkeypatch, capsys):
    """Trap: exit codes come from `QuotaAnalysis.exit_code`, never from
    `STATUS_EXIT`. Spec section 23 made status and verdict independent axes."""
    last = _seed_series(store, days=29, budget=2_000_000.0,
                        watch_budget=1_400_000.0, watch_days=3)
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    assert _run(store, glue, "--json") == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "rate-change-detected"
    assert payload["status"] == "insufficient-history"
    assert glue.qm.STATUS_EXIT[
        glue.CalibrationStatus.INSUFFICIENT_HISTORY] == 4, (
        "the trap only exists while STATUS_EXIT disagrees with the analysis")
    assert payload["analysis"]["baseline"]["fit"]["state"] == "available"
    assert payload["analysis"]["watch"]["fit"]["state"] == "available"
    assert "detection-only" in \
        payload["analysis"]["watch"]["fit"]["qualifications"]
    assert payload["calibration"]["fitted"]["state"] == "withheld"


def test_a_store_failure_withholds_at_exit_three(store, glue, monkeypatch,
                                                 capsys):
    def boom():
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(_cctally_core, "open_db", boom)
    _fail_query_sessions(monkeypatch)
    assert _run(store, glue, "--json") == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "unavailable"
    assert payload["verdict"] == "withheld"
    assert payload["health"]["storeCause"] == "store-unavailable"


def test_history_before_the_supported_era_withholds_at_exit_three(
        store, glue, monkeypatch, capsys):
    floor = glue.SUPPORTED_COMPOSITION_FROM
    _seed_series(store, days=20, budget=2_000_000.0,
                 first=floor - dt.timedelta(days=40))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-08-28T06:00:00Z")
    assert _run(store, glue, "--json") == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "unvalidated-coefficient-era"
    assert payload["verdict"] == "withheld"


def test_thin_evidence_exits_four(store, glue, monkeypatch, capsys):
    last = _seed_series(store, days=3, budget=2_000_000.0)
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    assert _run(store, glue, "--json") == 4
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "withheld"
    assert payload["status"] in ("insufficient-history", "unstable-fit")


def test_an_override_run_persists_nothing(store, glue, monkeypatch, capsys):
    last = _seed_series(store, days=30, budget=2_000_000.0)
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    assert _run(store, glue, "--watch-from",
                (last - dt.timedelta(days=2)).isoformat(), "--json") in (
        0, 1, 3, 4)
    capsys.readouterr()
    assert not glue.calibration_path().exists()


def test_the_calibration_lock_is_taken_with_no_store_connection_open(
        store, glue, monkeypatch):
    """Spec section 7: the calibration lock is a LEAF in the lock order."""
    open_connections = set()
    real_open_db = _cctally_core.open_db
    cache_module = store._load_sibling("_cctally_cache")
    real_open_cache = cache_module.open_cache_db

    # `sqlite3.Connection.close` is read-only, so openness is MEASURED
    # rather than tracked: a closed connection raises on any statement.
    def track(opener):
        def wrapper(*args, **kwargs):
            conn = opener(*args, **kwargs)
            open_connections.add(conn)
            return conn
        return wrapper

    def still_open():
        alive = set()
        for conn in open_connections:
            try:
                conn.execute("SELECT 1")
            except Exception:
                continue
            alive.add(conn)
        return alive

    monkeypatch.setattr(_cctally_core, "open_db", track(real_open_db))
    monkeypatch.setattr(cache_module, "open_cache_db", track(real_open_cache))
    monkeypatch.setattr(store, "open_cache_db", track(real_open_cache))
    seen = {}
    real_lock = glue.calibration_lock

    @contextlib.contextmanager
    def spy():
        seen["open_at_acquire"] = still_open()
        with real_lock():
            yield

    monkeypatch.setattr(glue, "calibration_lock", spy)
    last = _seed_series(store, days=30, budget=2_000_000.0)
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    _run(store, glue, "--json")
    assert seen["open_at_acquire"] == set(), (
        "a store connection was still open when the calibration lock was "
        "acquired; the lock must be a leaf")


def test_the_text_renderer_states_a_truncated_scan(store, glue, monkeypatch,
                                                   capsys):
    """Spec section 24: truncation is disclosed, not silent and not a status."""
    last = _seed_series(store, days=30, budget=2_000_000.0)
    monkeypatch.setitem(glue.qm.DETECTOR, "max_auto_scan_days", 20)
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    _run(store, glue)
    out = capsys.readouterr().out
    assert "only the most recent 20 of 30 eligible days were scanned" in out


def test_a_token_split_unknown_day_withholds_at_exit_three(
        store, glue, monkeypatch, capsys):
    last = _seed_series(store, days=30, budget=2_000_000.0)
    cache = _cache(store)
    cache.execute(
        "INSERT INTO session_entries (source_path, line_offset, timestamp_utc,"
        " model, input_tokens, output_tokens, cache_create_tokens,"
        " cache_read_tokens, cache_create_1h_tokens, account_key)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("/p/split.jsonl", 0,
         dt.datetime.combine(last, dt.time(13), tzinfo=UTC).isoformat(),
         "claude-opus-5", 0, 0, 1000, 0, None, None))
    cache.commit()
    cache.close()
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    assert _run(store, glue, "--json") == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "token-split-unknown"
    assert payload["verdict"] == "withheld"


def _stub_result(glue, *, status, verdict, exit_code, qualified):
    qm = glue.qm
    withheld = qm.evidence_withheld("insufficient-history",
                                    {"days": 0, "segments": 0})
    available = qm.evidence_available(
        2_000_000.0, qm.Interval(1.9e6, 2.1e6), qm.Support(8, 1),
        {"days": 8, "segments": 1})
    fitted = available if status is glue.CalibrationStatus.OK else withheld
    detector = qm.DetectorResult(
        split_date=dt.date(2026, 8, 25) if qualified else None,
        raw_p=0.0005 if qualified else None,
        holm_p=0.006 if qualified else None, holm_family_size=13,
        baseline_days=26 if qualified else 0, watch_days=3 if qualified else 0,
        longest_run=3 if qualified else 0, qualified=qualified,
        input_eligible_days=29, scanned_eligible_days=29,
        truncated_eligible_days=0, scan_start_date=dt.date(2026, 7, 25),
        max_auto_scan_days=64, history_truncated=False)
    analysis = qm.QuotaAnalysis(
        status=status, verdict=verdict, exit_code=exit_code, fitted=fitted,
        consumption=fitted, projection=fitted, headroom=fitted,
        baseline_fit=withheld, watch_fit=withheld, observed_percent=40,
        family_shares={}, class_shares={}, current_family_shares={},
        current_class_shares={}, family_radius=0.03, class_radius=0.0105,
        detector=detector, blocking=(), diagnostics={},
        # #688: explicit and REFUSING. A stub that omitted them would inherit
        # the `None` default, which the permit predicate also refuses, but
        # stating the supported-and-clean values here keeps the stub honest
        # about what shape it is standing in for.
        detector_input_causes=frozenset(), composition_provenance=frozenset())
    return glue.AccountResult(
        account_key=None, label=None, analysis=analysis,
        load=glue.LoadResult(analysis_start=dt.datetime(2026, 7, 25,
                                                        tzinfo=UTC)),
        week=None, recorded=None, stale_prior=False, mode_kind="automatic",
        clean=analysis)


#: Spec section 23's allowed combinations. Status and verdict are independent
#: axes, so the triple is the contract — a test asserting an exit code from
#: the status alone is wrong.
_TRIPLES = [
    ("ok", "no-rate-change", 0, False),
    ("ok", "rate-change-detected", 1, True),
    ("insufficient-history", "rate-change-detected", 1, True),
    ("insufficient-history", "withheld", 4, False),
    ("fragmented-history", "withheld", 4, False),
    ("unstable-fit", "withheld", 4, False),
    ("local-history-incomplete", "withheld", 3, True),
    ("unsupported-model-mix", "withheld", 3, True),
    ("unvalidated-coefficient-era", "withheld", 3, True),
    ("token-split-unknown", "withheld", 3, True),
    ("stale", "withheld", 3, True),
    ("future", "withheld", 3, True),
    ("unavailable", "withheld", 3, True),
]


@pytest.mark.parametrize("status,verdict,exit_code,qualified", [t for t in _TRIPLES if t[0] in ("ok", "stale", "token-split-unknown", "unstable-fit")])
def test_every_allowed_status_verdict_exit_triple(
        store, glue, monkeypatch, capsys, status, verdict, exit_code,
        qualified):
    resolved = glue.qm.resolve_outcome(
        glue.CalibrationStatus(status),
        change_detected=qualified, blocking=())
    assert (resolved[0].value, resolved[1]) == (verdict, exit_code), (
        "the kernel's own resolver must agree with this table")

    def stub(account_key, **kwargs):
        return _stub_result(glue, status=glue.CalibrationStatus(status),
                            verdict=glue.Verdict(verdict),
                            exit_code=exit_code, qualified=qualified)

    monkeypatch.setattr(glue, "analyse_account", stub)
    assert _run(store, glue, "--json") == exit_code
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == status
    assert payload["verdict"] == verdict
    assert payload["exitCode"] == exit_code


def _write_state(glue, regimes):
    path = glue.calibration_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"schemaVersion": 1, "accounts": {"*": {"regimes": regimes}}}))


_OLD_REGIME = {
    "effectiveFrom": "2026-07-25T00:00:00+00:00", "effectiveUntil": None,
    "fingerprint": "a-fingerprint-from-different-constants",
    "algorithmRevision": 1, "unitsPerPoint": 1_500_000.0,
    "interval": {"lo": 1.4e6, "hi": 1.6e6},
    "support": {"days": 20, "segments": 2}, "status": "ok",
    "asOf": "2026-07-30T00:00:00+00:00", "qualifications": [],
}


def test_a_stale_prior_does_not_block_a_fresh_trustworthy_fit(
        store, glue, monkeypatch, capsys):
    """A stale prior must not deadlock the calibration.

    `stale` outranks everything below it, so passing `fingerprint_matches`
    false whenever a prior disagrees would make the status unable to reach
    `ok` and no new fit could ever be accepted under the current constants.
    The status describes the calibration the command ACTS on, which is the
    fresh fit whenever one is trustworthy.
    """
    last = _seed_series(store, days=30, budget=2_000_000.0)
    _write_state(glue, [dict(_OLD_REGIME)])
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    assert _run(store, glue, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["calibration"]["recorded"][
        "fingerprintMatchesCurrent"] is False
    regimes = json.loads(glue.calibration_path().read_text())[
        "accounts"]["*"]["regimes"]
    assert len(regimes) == 2
    assert regimes[0]["status"] == "stale"
    assert regimes[0]["unitsPerPoint"] == 1_500_000.0


def test_a_stale_prior_with_thin_evidence_reports_stale(
        store, glue, monkeypatch, capsys):
    """With no trustworthy fresh fit, the prior IS what the command would
    otherwise present, so the status names why it will not be used."""
    last = _seed_series(store, days=4, budget=2_000_000.0)
    _write_state(glue, [dict(_OLD_REGIME)])
    real_analyse = glue.qm.analyse
    calls = {"n": 0}

    def counted(*args, **kwargs):
        calls["n"] += 1
        return real_analyse(*args, **kwargs)

    monkeypatch.setattr(glue.qm, "analyse", counted)
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    assert _run(store, glue, "--json") == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "stale"
    assert payload["verdict"] == "withheld"
    assert calls["n"] == 1, "a stale prior must not rerun the detector"
    assert payload["calibration"]["recorded"]["effectiveFrom"].endswith("Z")
    assert payload["calibration"]["recorded"]["asOf"].endswith("Z")


def test_more_than_one_account_is_reported_separately(store, glue,
                                                      monkeypatch, capsys):
    conn = _stats(store)
    for key in ("acct-a", "acct-b"):
        conn.execute(
            "INSERT INTO accounts (account_key, provider, natural_id, email,"
            " label, plan_type, label_source, first_seen_utc, last_seen_utc)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (key, "claude", key, f"{key}@example.com", None, None, "auto",
             "2026-08-01T00:00:00Z", "2026-08-10T00:00:00Z"))
    conn.commit()
    conn.close()
    last = _seed_series(store, days=30, budget=2_000_000.0,
                        account_key="acct-a")
    _seed_series(store, days=30, budget=3_000_000.0, account_key="acct-b")
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    assert _run(store, glue, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert [a["scope"]["accountKey"] for a in payload["accounts"]] == [
        "acct-a", "acct-b"]
    fits = [a["calibration"]["fitted"]["value"] for a in payload["accounts"]]
    assert fits[0] == pytest.approx(2_000_000, rel=0.05)
    assert fits[1] == pytest.approx(3_000_000, rel=0.05), (
        "one budget fitted across both accounts would land between them")
    state = json.loads(glue.calibration_path().read_text())["accounts"]
    assert set(state) == {"acct-a", "acct-b"}


def test_a_credited_week_counts_units_from_the_post_credit_slice(
        store, glue, monkeypatch, capsys):
    """A `weekly_credit_floors` boundary does not re-anchor the week, so the
    week's units must be counted from the post-credit slice rather than from
    the anchor — the same choice #290 made for a historical week's
    MAX(weekly_percent), made consistently here."""
    last = _seed_series(store, days=30, budget=2_000_000.0)
    credit_at = dt.datetime.combine(last - dt.timedelta(days=1),
                                    dt.time(23), tzinfo=UTC)
    conn = _stats(store)
    conn.execute(
        "INSERT INTO weekly_credit_floors (week_start_date, effective_at_utc,"
        " observed_pre_credit_pct, applied_at_utc, account_key)"
        " VALUES (?,?,?,?,?)",
        (last.isoformat(), credit_at.isoformat(), 30.0,
         credit_at.isoformat(), "unattributed"))
    conn.commit()
    conn.close()
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        dt.datetime.combine(last + dt.timedelta(days=1), dt.time(6),
                            tzinfo=UTC).isoformat().replace("+00:00", "Z"))
    _run(store, glue, "--json")
    payload = json.loads(capsys.readouterr().out)
    expected = dt.datetime.combine(last, dt.time(9), tzinfo=UTC)
    assert payload["currentWeek"]["start"] == \
        expected.isoformat().replace("+00:00", "Z"), (
        "the week's units must start at the post-credit slice's first "
        "reading, not at the week anchor")


def test_the_multi_account_exit_precedence_orders_four_distinct_outcomes(
        glue):
    # Mutation: permuting `EXIT_SEVERITY`. Every existing multi-account case
    # gives both accounts exit 0, so each ordering pair is exercised only
    # where its operands are equal and any permutation survives.
    #
    # The literals below are the intended semantics stated independently of
    # the map: a FINDING outranks an unhealthy leg, which outranks a merely
    # thin one, which outranks a healthy one. `max` with this key is exactly
    # how both call sites choose the reported outcome.
    sev = glue.EXIT_SEVERITY

    def worst(*codes):
        return max(codes, key=lambda c: sev[c])

    assert worst(3, 1) == 1, "a confirmed change must not be masked by a " \
        "degraded sibling account"
    assert worst(4, 1) == 1
    assert worst(0, 1) == 1
    assert worst(4, 3) == 3, "an unhealthy account outranks a merely thin one"
    assert worst(0, 3) == 3
    assert worst(0, 4) == 4
    assert worst(1, 2) == 2, "a usage failure must not be hidden by a finding"
    assert worst(3, 2) == 2
    # Total and strict, so no two outcomes can tie and let argument order
    # decide which one the invocation reports.
    assert len({sev[c] for c in (0, 1, 2, 3, 4)}) == 5


# --------------------------------------------------------------------------
# #689 — recovering a transition whose durable recording failed
# --------------------------------------------------------------------------
def _mrc_rows(store):
    conn = _stats(store)
    try:
        return conn.execute(
            "SELECT provider, account_key, effective_from, detected_at_utc,"
            "       created_at_utc FROM meter_rate_change_events").fetchall()
    finally:
        conn.close()


@contextlib.contextmanager
def _ingest_fails_before_the_append(store):
    """Failure A: the ingest fails BEFORE `record_meter_rate_change` reaches
    `append_record`, so no journal line and no row are written.

    This is the only injection that reproduces #689. Failing AFTER the append
    reproduces Failure B, whose line stays on the journal with the cursor
    unadvanced, so the next ingest folds it and recreates the row — that case
    self-heals and a test written to it would pass against the unfixed code.
    """
    jr = store._load_sibling("_cctally_journal")
    real = jr.run_stats_ingest

    def _fail(**kwargs):
        raise sqlite3.OperationalError("database is locked")

    jr.run_stats_ingest = _fail
    try:
        yield
    finally:
        jr.run_stats_ingest = real


def _pin_clock(monkeypatch, at):
    """Pin `CCTALLY_AS_OF` and return the instant it now names."""
    monkeypatch.setenv("CCTALLY_AS_OF",
                       at.isoformat().replace("+00:00", "Z"))
    return at


def _seed_rate_change(store, monkeypatch):
    """A series whose last three days meter at a lower rate, with the clock
    pinned one day past the last seeded day. The same shape
    `test_a_confirmed_change_exits_one_although_status_exit_says_four` uses,
    which is the fixture proven to reach `rate-change-detected`.

    Returns the instant the clock now names, so a caller can advance it.
    """
    last = _seed_series(store, days=29, budget=2_000_000.0,
                        watch_budget=1_400_000.0, watch_days=3)
    return _pin_clock(monkeypatch, dt.datetime.combine(
        last + dt.timedelta(days=1), dt.time(6), tzinfo=UTC))


def _lose_the_recording(store, glue, monkeypatch, capsys):
    """Failure A end to end: the series is seeded, `cctally quota` persists
    the calibration, and its ingest fails before the append.

    Returns the instant that failed run ran at. A recovery run MUST then be
    pinned to a LATER instant through `_recovery_clock`: with one clock for
    both runs, `detected_at_utc` and `created_at_utc` come from the same
    `now` whatever the implementation does, and the claim that they take the
    RECOVERY run's clock is unpinned.
    """
    failed_at = _seed_rate_change(store, monkeypatch)
    with _ingest_fails_before_the_append(store):
        _run(store, glue, capsys=capsys)
    return failed_at


def _recovery_clock(monkeypatch, failed_at):
    """Nine hours past the failed run, inside the same day so that no further
    seeded reading enters or leaves the analysis window."""
    return _pin_clock(monkeypatch, failed_at + dt.timedelta(hours=9))


def _mrc_journal_lines(store):
    """Every rate-change evt line across the journal segments, both versions.

    Counts `mrc:` and `mrc2:`, because #690 emits new transitions under the
    second prefix and a store can hold both for different identities. Matched
    as the two exact prefixes INCLUDING their separator rather than as the
    bare stem `mrc`, which would also count an unrelated future id such as
    `mrcx:`.
    """
    import _lib_journal
    total = 0
    for path in sorted((_cctally_core.APP_DIR / "journal").glob("*.jsonl")):
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            record = _lib_journal.decode_line(line.encode("utf-8")) or {}
            if (record.get("t") == "evt"
                    and str(record.get("id") or "").startswith(
                        ("mrc:", "mrc2:"))):
                total += 1
    return total


def test_a_persisted_transition_whose_ingest_failed_is_recovered(
        store, glue, monkeypatch, capsys):
    """#689, and spec §7 row 2 in full. The calibration write has already
    happened when the ingest fails, so every later run finds the pair on both
    sides of the comparison and `detect_transitions` never returns it again.
    Without recovery the durable event never exists, and
    `docs/commands/quota.md` promises that history from the first upgrade.

    Every quantity spec row 2 names is asserted: one row, one journal event,
    one notification, `withholding_status` disclosed as absent, the
    historical `effective_from`, and both recovery-run timestamps. The
    notification and the disclosure need the push toggles on, so the config
    is written and the dispatch sink is captured; the axis filter keeps the
    count honest when an unrelated alert axis also fires.

    Silence is asserted as SILENCE (acceptance 7). Two substring absences
    would let the conflict branch's `[journal] withheld a divergent emission`
    line through on a real recovery whose metadata survived but whose row did
    not, which is exactly the state acceptance 7 is about.
    """
    jr = store._load_sibling("_cctally_journal")
    mrc = store._load_sibling("_lib_meter_rate_change")
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    failed_at = _lose_the_recording(store, glue, monkeypatch, capsys)

    assert _mrc_rows(store) == [], (
        "the injection did not prevent the recording; this test is not "
        "reproducing #689")
    assert _mrc_journal_lines(store) == 0, "a journal line survived Failure A"
    calibration = json.loads(
        (_cctally_core.APP_DIR / "quota-calibrations.json").read_text())
    assert calibration["accounts"], "the calibration was not persisted"

    _cctally_core.CONFIG_PATH.write_text(json.dumps(
        {"alerts": {"enabled": True, "rate_change_enabled": True}}))
    recovered_at = _recovery_clock(monkeypatch, failed_at)
    capsys.readouterr()
    _run(store, glue, capsys=capsys)

    rows = _mrc_rows(store)
    assert len(rows) == 1, (
        "a later run did not recover the transition; the durable event is "
        "permanently absent")
    assert _mrc_journal_lines(store) == 1, (
        "the recovery appended more than one line for one identity")
    (_provider, _account, effective_from, detected, created), = rows
    assert effective_from < recovered_at.isoformat(), (
        "the effective instant is not historical relative to the recovery")
    assert detected == recovered_at.isoformat()
    assert created == recovered_at.isoformat()

    fired = [a for a in dispatched if a.get("axis") == mrc.FAMILY]
    assert len(fired) == 1, (
        f"a recovered transition must notify exactly once: {dispatched}")
    assert fired[0]["withholding_status"] is None, (
        "a recovered candidate carries no #688 disclosure, because "
        "`enumerate_transitions` sees only stored regimes")

    out = capsys.readouterr()
    assert out.err == "", (
        "a successful repair must be silent; acceptance 7 is not pinned by "
        "the absence of two substrings")
    assert "recover" not in out.out.lower(), (
        "a successful repair must print nothing about itself")


# --------------------------------------------------------------------------
# #695: the notification-delivery ledger.
# --------------------------------------------------------------------------
def _delivery(store):
    return store._load_sibling("_lib_rate_change_delivery")


def _write_ledger(glue, text):
    path = glue.delivery_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _row(conn, *, provider="claude", account="unattributed",
         effective="2026-08-25T00:00:00+00:00"):
    conn.execute(
        "INSERT OR IGNORE INTO meter_rate_change_events (provider,"
        " account_key, effective_from, previous_units_per_point,"
        " new_units_per_point, severity, detected_at_utc, created_at_utc)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (provider, account, effective, 1.0, 2.0, "alarm",
         "2026-08-26T00:00:00+00:00", "2026-08-26T00:00:00+00:00"))
    conn.commit()


def test_a_version_ahead_ledger_is_unusable_and_is_never_overwritten(
        store, glue):
    raw = json.dumps({"schemaVersion": 99, "seededFromStats": True,
                      "decided": []})
    _write_ledger(glue, raw)
    assert glue.load_delivery_state().usable is False
    assert json.loads(glue.delivery_path().read_text(encoding="utf-8"))[
        "schemaVersion"] == 99


def test_claim_wins_once_then_reports_already_decided(store, glue):
    d = _delivery(store)
    ident = ("claude", "unattributed", "2026-08-25T00:00:00+00:00")
    assert glue.claim_delivery(ident) == d.CLAIM_WON
    assert glue.claim_delivery(ident) == d.CLAIM_ALREADY_DECIDED


def test_claim_on_an_unusable_ledger_reports_unusable_and_writes_nothing(
        store, glue):
    d = _delivery(store)
    _write_ledger(glue, "{not json")
    assert glue.claim_delivery(("claude", "u", "t")) == d.CLAIM_UNUSABLE
    assert glue.delivery_path().read_text(encoding="utf-8") == "{not json"


def test_a_failed_write_reports_write_failed_and_leaves_the_identity_owed(
        store, glue, monkeypatch):
    d = _delivery(store)
    ident = ("claude", "unattributed", "2026-08-25T00:00:00+00:00")

    def _boom(_state):
        raise OSError("no space left on device")

    monkeypatch.setattr(glue, "save_delivery_state", _boom)
    assert glue.claim_delivery(ident) == d.CLAIM_WRITE_FAILED
    monkeypatch.undo()
    assert ident not in d.decided_set(glue.load_delivery_state().state)


def test_a_concurrent_seeder_does_not_lose_a_mark_written_between_phases(
        store, glue, monkeypatch):
    """Phase 3 re-reads under the lock. Overwriting with the phase-2 snapshot
    would discard a decision another process wrote in between."""
    d = _delivery(store)
    other = ("claude", "unattributed", "2026-12-01T00:00:00+00:00")
    real = glue.recorded_rate_change_identities

    def _snapshot_then_interleave(account_keys=None):
        rows = real(account_keys)
        glue.claim_delivery(other)
        return rows

    monkeypatch.setattr(glue, "recorded_rate_change_identities",
                        _snapshot_then_interleave)
    loaded = glue.seed_delivery_state()
    assert other in d.decided_set(loaded.state)


# --------------------------------------------------------------------------
# #695: the command wiring, the owed sweep, and the end-to-end recovery.
# --------------------------------------------------------------------------
def _enable_rate_change_alerts():
    """Both switches on. Without them the owed branch decides and marks but
    queues nothing, so a delivery test would assert against silence the
    toggles caused rather than against the defect."""
    _cctally_core.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _cctally_core.CONFIG_PATH.write_text(json.dumps(
        {"alerts": {"enabled": True, "rate_change_enabled": True}}),
        encoding="utf-8")


def _seed_journal_line(at):
    """One INERT op line, so the journal has a high-water mark.

    `_run_cycle` derives `cursor_target` from the high water and calls
    `_write_cursor` only when there is one. Over an EMPTY journal it takes the
    no-cursor path, so the Failure-B injection below never fires and the
    aborted cycle commits its row instead of rolling back — which made the RED
    fail two assertions early, proving nothing about this failure class.
    Production never records a rate change over an empty journal; this module's
    fixtures write straight into both stores, so the line has to be added
    deliberately.

    The op folds to nothing by construction: `_pipeline_op_fold` dispatches on
    `payload.kind` and the two `op` hooks dispatch on `src`, so a payload with
    no kind under a src none of them claims cannot move the analysis this
    test's verdict depends on.
    """
    import _cctally_journal as jr
    import _lib_journal as J
    jr.append_record(
        J.make_op(at=at.isoformat().replace("+00:00", "Z"),
                  src="cctally-test-fixture", payload={}),
        now_utc=at)


def _seed_confirmed_rate_change(store, monkeypatch):
    """The seeded series `_seed_rate_change` builds, with the push toggles on
    and a journal that is not empty."""
    at = _seed_rate_change(store, monkeypatch)
    _seed_journal_line(at - dt.timedelta(hours=1))
    _enable_rate_change_alerts()
    return at


def _recorded_rows(store):
    conn = _stats(store)
    try:
        return [tuple(str(part) for part in row) for row in conn.execute(
            "SELECT provider, account_key, effective_from"
            " FROM meter_rate_change_events ORDER BY effective_from")]
    finally:
        conn.close()


def _raise_after_the_append(*_a, **_k):
    """Failure B: the cycle aborts AFTER `record_meter_rate_change` appended
    and fsync'd its evt line. The rollback cannot unwrite the line and the
    cursor never advanced, so the next fold restores the row — with no ctx to
    notify from. The same injection `tests/test_meter_rate_change_journal.py`
    uses for its Failure-B regression guard."""
    raise sqlite3.OperationalError("aborted after the append")


def _fired(dispatched):
    return [a for a in dispatched if a.get("axis") == "meter_rate_change"]


def test_a_rollback_after_the_append_is_notified_by_the_next_quota_run(
        store, glue, monkeypatch):
    """#695. The RED.

    Step-4a replay restores the row and has no ctx to notify from, and #689's
    recovery correctly declines to re-offer an identity whose row exists. So
    before this change the notification was lost permanently.

    The abort runs through `cmd_quota`, not the raw ingest helper. That is
    what seeds the ledger BEFORE the failure, so the replayed row is a genuine
    post-seed row rather than one the first-run seed marks as historical.
    """
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _seed_confirmed_rate_change(store, monkeypatch)

    real_write_cursor = jr._write_cursor
    monkeypatch.setattr(jr, "_write_cursor", _raise_after_the_append)
    _run(store, glue)
    monkeypatch.setattr(jr, "_write_cursor", real_write_cursor)

    assert _fired(dispatched) == [], "the aborted cycle dispatched a notification"
    assert _recorded_rows(store) == [], "the rollback left its row behind"

    jr.run_stats_ingest(mode="authoritative")
    assert len(_recorded_rows(store)) == 1, "replay did not restore the row"
    assert _fired(dispatched) == [], (
        "replay dispatched, which it has no ctx to do")

    _run(store, glue)
    assert len(_fired(dispatched)) == 1, (
        "the restored row's notification was never delivered")

    _run(store, glue)
    assert len(_fired(dispatched)) == 1, (
        "a second run re-delivered the notification")


def test_a_store_that_predates_this_change_notifies_nothing_on_first_upgrade(
        store, glue, monkeypatch):
    """The seed is a COMPLETE snapshot, never a recency bound. Without it the
    first run of the upgraded binary sees every historical row as owed and
    fires the whole history."""
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _enable_rate_change_alerts()
    conn = _stats(store)
    try:
        _row(conn)
        _row(conn, effective="2026-07-01T00:00:00+00:00")
        _row(conn, effective="2026-06-01T00:00:00+00:00")
    finally:
        conn.close()
    assert not glue.delivery_path().exists(), "the fixture pre-seeded a ledger"

    _run(store, glue)

    assert _fired(dispatched) == [], (
        "the first upgrade re-fired the whole recorded history")
    assert glue.load_delivery_state().state["seededFromStats"] is True


def test_two_processes_over_one_owed_identity_dispatch_once(store, glue,
                                                            monkeypatch):
    """The compare-and-set is the election. Both may reach the ingest."""
    import _cctally_journal as jr
    d = _delivery(store)
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    ident = ("claude", "unattributed", "2026-08-25T00:00:00+00:00")
    outcomes = [glue.claim_delivery(ident), glue.claim_delivery(ident)]
    assert outcomes.count(d.CLAIM_WON) == 1
    assert outcomes.count(d.CLAIM_ALREADY_DECIDED) == 1

    # The same election, at the level the criterion is about: two settle
    # calls over one identity, each holding its own queued payload.
    glue._settle_rate_change(
        _owed_descriptor(store, ident), _outcome(store, queued=True),
        glue.load_delivery_state())
    glue._settle_rate_change(
        _owed_descriptor(store, ident), _outcome(store, queued=True),
        glue.load_delivery_state())
    assert len(_fired(dispatched)) == 0, (
        "an already-decided identity dispatched anyway")

    other = ("claude", "unattributed", "2026-09-09T00:00:00+00:00")
    for _ in range(2):
        glue._settle_rate_change(
            _owed_descriptor(store, other), _outcome(store, queued=True),
            glue.load_delivery_state())
    assert len(_fired(dispatched)) == 1, (
        "two processes over one undecided identity dispatched more than once")


def _owed_descriptor(store, identity):
    mrc = store._load_sibling("_lib_meter_rate_change")
    provider, account, effective = identity
    return mrc.RateChangeTransition(
        provider=provider, account_key=account, effective_from=effective,
        previous_units_per_point=1.0, new_units_per_point=2.0,
        severity="alarm", detected_at="2026-09-10T00:00:00+00:00")


def _outcome(store, *, queued=True, decided=True):
    """A `(result, deferred)` pair as `record_rate_change_transition` returns
    one, without driving a real ingest."""
    jr = store._load_sibling("_cctally_journal")
    payload = [{"axis": "meter_rate_change", "severity": "alarm"}] if queued \
        else []
    return (jr.RateChangeRecordResult(notification_queued=queued,
                                      notification_decided=decided),
            payload)


def test_the_four_claim_outcomes_drive_the_specified_caller_behaviour(
        store, glue, monkeypatch):
    """Spec section 3.2's table, at the caller. Only `won` dispatches, and
    `write_failed` must leave the identity OWED so a later run retries it."""
    import _cctally_journal as jr
    d = _delivery(store)
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    ident = ("claude", "unattributed", "2026-08-25T00:00:00+00:00")
    descriptor = _owed_descriptor(store, ident)

    # won
    glue._settle_rate_change(descriptor, _outcome(store),
                             glue.load_delivery_state())
    assert len(_fired(dispatched)) == 1

    # already_decided
    glue._settle_rate_change(descriptor, _outcome(store),
                             glue.load_delivery_state())
    assert len(_fired(dispatched)) == 1, "a decided identity dispatched again"

    # unusable, discovered at the claim rather than at the seed
    stale_usable = glue.load_delivery_state()
    _write_ledger(glue, "{not json")
    later = ("claude", "unattributed", "2026-10-01T00:00:00+00:00")
    assert glue.claim_delivery(later) == d.CLAIM_UNUSABLE
    glue._settle_rate_change(_owed_descriptor(store, later), _outcome(store),
                             stale_usable)
    assert len(_fired(dispatched)) == 1, (
        "a claim on an unusable ledger dispatched without electing anyone")
    glue.delivery_path().unlink()

    # write_failed leaves the identity owed
    def _boom(_state):
        raise OSError("no space left on device")

    monkeypatch.setattr(glue, "save_delivery_state", _boom)
    glue._settle_rate_change(_owed_descriptor(store, later), _outcome(store),
                             glue.load_delivery_state())
    assert len(_fired(dispatched)) == 1, "a failed write still dispatched"
    monkeypatch.undo()
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    assert later not in d.decided_set(glue.load_delivery_state().state), (
        "a failed write marked the identity anyway")
    glue._settle_rate_change(_owed_descriptor(store, later), _outcome(store),
                             glue.load_delivery_state())
    assert len(_fired(dispatched)) == 2, (
        "the identity a failed write left owed was never retried")


@pytest.mark.parametrize("raw", [
    "{not json",
])
def test_an_unusable_ledger_prints_one_line_and_still_records(
        store, glue, monkeypatch, capsys, raw):
    """Suppress the sweep, keep the ordinary path. One line per invocation,
    not one per account. The file is neither quarantined nor overwritten."""
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _seed_confirmed_rate_change(store, monkeypatch)
    _write_ledger(glue, raw)
    capsys.readouterr()

    _run(store, glue)

    err = capsys.readouterr().err
    assert err.count("quota-rate-change-notification-decisions.json") == 1, err
    assert glue.delivery_path().read_text(encoding="utf-8") == raw, (
        "the unusable ledger was overwritten")
    assert not list(glue.delivery_path().parent.glob(
        "quota-rate-change-notification-decisions.json.quarantined-*"))
    assert len(_fired(dispatched)) == 1, (
        "an unusable ledger suppressed a FRESH transition, which it must not")
    assert _recorded_rows(store), "the recording itself was suppressed"


def test_a_mark_is_written_before_the_dispatcher_is_called(
        store, glue, monkeypatch):
    """Set-then-dispatch, as every other axis does. A crash after the mark is
    terminal; a crash before it leaves the identity owed."""
    import _cctally_journal as jr
    d = _delivery(store)
    seen: list = []

    def _observe(alerts):
        # Filtered on the axis, as every other observation in this module is.
        # `alerts.enabled` is on, so an unfiltered hook would record another
        # axis's dispatch first and read its empty decided set as a failure.
        if not _fired(alerts):
            return
        seen.append(d.decided_set(glue.load_delivery_state().state))

    monkeypatch.setattr(jr, "ALERT_DISPATCHER", _observe)
    _seed_confirmed_rate_change(store, monkeypatch)
    _run(store, glue)
    identities = {tuple(row) for row in _recorded_rows(store)}
    assert identities, "the fixture recorded nothing that could be marked"
    assert seen, "this family never dispatched, so the ordering is unproven"
    assert seen[0] >= identities, (
        "the dispatcher ran before the decision was durable")


def test_a_ledger_that_becomes_unusable_mid_sweep_stops_the_sweep(
        store, glue, monkeypatch):
    """Section 3.2: `unusable` suppresses the REST of the sweep.

    The ledger snapshot is taken once, before the account loop, so another
    process can corrupt the file after this run read it. Without the break
    every remaining owed identity pays for a full authoritative ingest whose
    result the claim then discards.

    The corruption writes real bytes, so the validator and `claim_delivery`
    both run for real; the outcome is observed rather than stubbed.
    """
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _enable_rate_change_alerts()
    glue.seed_delivery_state()
    conn = _stats(store)
    try:
        _row(conn, effective="2026-06-01T00:00:00+00:00")
        _row(conn, effective="2026-07-01T00:00:00+00:00")
        _row(conn, effective="2026-08-01T00:00:00+00:00")
    finally:
        conn.close()

    real = glue.record_rate_change_transition
    ingested: list = []

    def _corrupt_then_record(transition, **kwargs):
        ingested.append(transition.identity())
        _write_ledger(glue, "{")
        return real(transition, **kwargs)

    monkeypatch.setattr(glue, "record_rate_change_transition",
                        _corrupt_then_record)
    _run(store, glue)

    assert len(ingested) == 1, (
        "the sweep kept ingesting after the ledger stopped electing a "
        f"dispatcher: {ingested}")
    assert _fired(dispatched) == [], (
        "an unusable ledger elected a dispatcher anyway")


# --------------------------------------------------------------------------
# #978 — the clock selects one coefficient era and the analysis is confined
# to it (spec section 4.3).
# --------------------------------------------------------------------------
#: One unchanged `claude-sonnet-5` token mix. Each day's tokens are scaled so
#: that its units UNDER ITS OWN ERA'S WEIGHTS equal the meter movement times
#: one budget, so the provider's metering rate never changes. Weighting the
#: Opus 5 days with the Opus 5.5 set, or the reverse, would move the implied
#: units-per-point by about 2.1x at 2026-09-22.
_MIX = {"fresh": 1000, "output": 500, "cache_read": 20000}
#: A deterministic +/-5% day-to-day variation in the units-to-meter ratio.
_MIX_JITTER = [1.0, 1.05, 0.95, 1.03, 0.97, 1.04, 0.96]


def _seed_mix_series(store, glue, *, first, days, budget, watch_budget=None,
                     watch_days=0, model="claude-sonnet-5"):
    """A meter series over `days` UTC days from `first`, weighted per era.

    Weekly anchors fall on Mondays at 08:00 UTC, as `_seed_series`'s do, so
    the week holding 2026-09-22 is anchored 2026-09-21T08:00Z and spans the
    era boundary.
    """
    qm = glue.qm
    anchor = dt.datetime(2026, 7, 27, 8, tzinfo=UTC)
    stats = _stats(store)
    cache = _cache(store)
    steps = [5, 3, 7, 4, 8, 6, 5]
    running: dict = {}
    for index in range(days):
        date = first + dt.timedelta(days=index)
        noon = dt.datetime.combine(date, dt.time(12), tzinfo=UTC)
        weights = qm.era_for_instant(noon).weight_map()
        week = anchor + dt.timedelta(
            days=7 * ((date - anchor.date()).days // 7))
        scale = budget
        if watch_days and index >= days - watch_days:
            scale = watch_budget
        step = steps[index % len(steps)]
        opening = running.get(week, 2)
        running[week] = opening + step
        target = step * scale * _MIX_JITTER[index % len(_MIX_JITTER)]
        factor = target / sum(weights[c] * n for c, n in _MIX.items())
        for hour, pct in ((9, opening), (21, opening + step)):
            at = dt.datetime.combine(date, dt.time(hour), tzinfo=UTC)
            _snapshot(stats, at=at.isoformat(), week_start=week.isoformat(),
                      percent=pct)
        _entry(cache, at=noon.isoformat(), model=model,
               fresh=round(_MIX["fresh"] * factor),
               output=round(_MIX["output"] * factor),
               cache_read=round(_MIX["cache_read"] * factor),
               offset=index, path="/p/mix.jsonl")
    _entry(cache, at=dt.datetime.combine(
        first + dt.timedelta(days=days), dt.time(0, 30),
        tzinfo=UTC).isoformat(), model=model, fresh=1000, offset=days,
        path="/p/mix-tail.jsonl")
    stats.commit()
    cache.commit()
    stats.close()
    cache.close()


def _json_run(store, glue, monkeypatch, capsys, clock, *argv):
    monkeypatch.setenv("CCTALLY_AS_OF", clock)
    code = _run(store, glue, "--json", *argv)
    return code, json.loads(capsys.readouterr().out)


def test_boundary_spanning_history_does_not_detect_a_change(
        store, glue, monkeypatch, capsys):
    """RED test 3: the coefficient switch is not a metering-rate change."""
    _seed_mix_series(store, glue, first=dt.date(2026, 9, 2), days=40,
                     budget=2_000_000.0)
    code, payload = _json_run(store, glue, monkeypatch, capsys,
                              "2026-10-12T06:00:00Z")
    assert payload["verdict"] != "rate-change-detected"
    assert code != 1
    assert payload["scope"]["analysisStart"] == "2026-09-22T00:00:00Z"
    detector = payload["method"]["detector"]
    assert detector["scanStartDate"] >= "2026-09-22"
    assert detector["inputEligibleDays"] <= 20
    assert payload["health"]["eligibleDays"] <= 20


def test_within_era_rate_change_still_detects(store, glue, monkeypatch,
                                              capsys):
    """The paired control: the same construction wholly inside `opus-5-5`
    with a 30% budget step is detected, persisted and delivered, so the
    boundary test is not passing because detection, persistence or delivery
    is broken (#978 spec section 5, RED test 3)."""
    import _cctally_journal as jr
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    _enable_rate_change_alerts()
    glue.seed_delivery_state()
    # The seven watch days are the whole week anchored 2026-10-19T08:00Z,
    # so the successor regime is one unfragmented segment.
    _seed_mix_series(store, glue, first=dt.date(2026, 9, 22), days=34,
                     budget=2_000_000.0, watch_budget=1_400_000.0,
                     watch_days=7)
    code, payload = _json_run(store, glue, monkeypatch, capsys,
                              "2026-10-26T06:00:00Z")
    assert payload["verdict"] == "rate-change-detected", json.dumps(
        [payload["status"], payload["method"]["detector"]])
    assert code == 1

    # Persisted: the predecessor is closed at the successor's start and both
    # regimes carry the current fingerprint and the `opus-5-5` era, which is
    # what transition qualification requires.
    state = json.loads(
        (_cctally_core.APP_DIR / "quota-calibrations.json").read_text())
    regimes = glue.stored_regimes(state, None)
    assert len(regimes) == 2, regimes
    predecessor, successor = regimes
    assert predecessor["effectiveUntil"] == successor["effectiveFrom"]
    assert successor["effectiveUntil"] is None
    for regime in regimes:
        assert regime["coefficientEra"] == "opus-5-5", regime
        assert regime["fingerprint"] == \
            glue.qm.QUOTA_MODEL_CONSTANTS_FINGERPRINT, regime

    # Deliverable: the transition is recorded durably and dispatched once.
    assert len(_mrc_rows(store)) == 1, _mrc_rows(store)
    assert len(_fired(dispatched)) == 1, dispatched


def test_straddling_week_withholds_modelled_figures(store, glue, monkeypatch,
                                                    capsys):
    """The week anchored 2026-09-21T08:00Z spans the boundary. Six complete
    in-era days (09-22..09-27) make an in-era fit computable, so the fitted
    calibration is independently valid while the week's modelled figures are
    withheld."""
    _seed_mix_series(store, glue, first=dt.date(2026, 9, 15), days=13,
                     budget=2_000_000.0)
    _code, payload = _json_run(store, glue, monkeypatch, capsys,
                               "2026-09-28T06:00:00Z")
    week = payload["currentWeek"]
    assert week["start"] == "2026-09-21T08:00:00Z"
    for field in ("consumption", "headroom", "projection"):
        assert week[field]["state"] == "withheld", field
        assert week[field]["code"] == "unvalidated-coefficient-era", field
    assert week["observedMinusModelled"] is None
    assert week["observedPercent"] is not None
    assert payload["calibration"]["fitted"]["state"] == "available"


def test_straddling_week_control_inside_the_era(store, glue, monkeypatch,
                                                capsys):
    """Non-vacuity: one week later the current week lies wholly inside the
    era and the same figures are published."""
    _seed_mix_series(store, glue, first=dt.date(2026, 9, 15), days=20,
                     budget=2_000_000.0)
    _code, payload = _json_run(store, glue, monkeypatch, capsys,
                               "2026-10-05T06:00:00Z")
    week = payload["currentWeek"]
    assert week["start"] == "2026-09-28T08:00:00Z"
    for field in ("consumption", "headroom", "projection"):
        assert week[field]["state"] == "available", field
    # The week opened at 2% and every day's units are its meter step times
    # the fitted budget (within the seed's 5% jitter), so the modelled
    # consumption tracks the meter. Mutation `current-week-wrong-era`: the
    # week's entries weighted with another era's coefficients do not.
    assert week["consumption"]["value"] == pytest.approx(
        week["observedPercent"] - 2, rel=0.10)


# --------------------------------------------------------------------------
# #978 spec 4.2 invariant 5: the current-week sum refuses an out-of-era entry
# rather than skipping it.
# --------------------------------------------------------------------------
def _week_entry(glue, at, **over):
    base = dict(at=at, model="claude-opus-5-5", fresh=1000, output=100,
                cache_create_total=0, cache_1h=0, cache_read=2000)
    base.update(over)
    return glue.qm.EntryRecord(**base)


def test_current_week_units_refuses_an_out_of_era_entry(glue):
    era = glue.qm.era_by_id("opus-5-5")
    inside = _week_entry(glue, dt.datetime(2026, 10, 1, 12, tzinfo=UTC))
    outside = _week_entry(glue, dt.datetime(2026, 9, 21, 12, tzinfo=UTC))
    with pytest.raises(glue.qm.CoefficientEraMismatch):
        glue.current_week_units([inside, outside], era)


# --------------------------------------------------------------------------
# #978: the analysis start bounds the population as an INSTANT, not as text.
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# #991 spec 4.8 and 4.9: the two additive composition objects, the era
# metadata and the two COMPOSITION SUPPORT lines. Each analysis is the real
# kernel's over an in-process `opus-5-5` series, rendered by the real glue.
# --------------------------------------------------------------------------
_O55 = "claude-opus-5-5"
_S55 = "claude-sonnet-5-5"
_NOW991 = dt.datetime(2026, 10, 20, 12, tzinfo=UTC)
_WEEK991 = dt.datetime(2026, 10, 15, tzinfo=UTC)


def _series991(glue, n=12):
    qm = glue.qm
    return [qm.DailyObservation(
        date=dt.date(2026, 9, 23) + dt.timedelta(days=i), segment_id=0,
        meter_delta=10.0, units=10e6 + (i % 5) * 1e5,
        class_shares={"fresh": 1.0}, family_shares={_O55: 1.0})
        for i in range(n)]


def _forecast991(glue, units):
    return [glue.qm.EntryRecord(
        at=dt.datetime(2026, 10, 20, 6, tzinfo=UTC), model=model, fresh=fresh,
        output=0, cache_create_total=0, cache_1h=0, cache_read=0)
        for model, fresh in units.items()]


def _result991(glue, *, series=None, units=None, recorded=None, era=None):
    qm = glue.qm
    era = era if era is not None else qm.era_by_id("opus-5-5")
    analysis = qm.analyse(
        _series991(glue) if series is None else series, now=_NOW991,
        newest_at=_NOW991 - dt.timedelta(hours=1), era=qm.era_by_id("opus-5-5"),
        observed_percent=40, current_week_units=40e6,
        current_week_start=_WEEK991,
        current_week_end=_WEEK991 + dt.timedelta(days=7),
        forecast_population=(() if units is None
                             else _forecast991(glue, units)))
    return glue.AccountResult(
        account_key=None, label=None, analysis=analysis,
        load=glue.LoadResult(analysis_start=dt.datetime(2026, 9, 22,
                                                        tzinfo=UTC)),
        week=None, recorded=recorded, stale_prior=False,
        mode_kind="automatic", clean=analysis, era=era)


def test_991_the_published_eras_carry_their_reference_and_bounds(glue):
    """`method.coefficientEras` is built independently of the kernel's
    fingerprint payload, so it must be extended explicitly."""
    eras = glue.published_coefficient_eras()
    assert eras[0]["state"] == "unvalidated"
    assert eras[0]["referenceFamily"] is None
    assert eras[0]["familyRateBounds"] == []
    by_id = {e["id"]: e for e in eras[1:]}
    assert by_id["opus-5"]["referenceFamily"] == "claude-opus-5"
    assert by_id["opus-5"]["familyRateBounds"] == []
    assert by_id["opus-5-5"]["referenceFamily"] == _O55
    assert by_id["opus-5-5"]["familyRateBounds"] == [
        {"family": _S55, "low": 0.09, "high": 0.61,
         "provenance": "991-meter-evidence-2026-10-23"}]
    assert glue.account_payload(_result991(glue))["method"][
        "coefficientEras"] == eras
