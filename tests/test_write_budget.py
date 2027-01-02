"""#901 spec §5.6: the write-budget kernel (G5).

The kernel is pure, so every case drives it with literal samples and instants.
"""
import pathlib
import sys

import pytest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import _lib_write_budget as wb  # noqa: E402

S = 1_000_000_000
MiB = wb.MiB
GiB = wb.GiB
def _samples(start_s, end_s, step_s, *, bytes_at, pubs_at=lambda t: 0):
    return [
        wb.CounterSample(t_ns=t * S, bytes=bytes_at(t), publications=pubs_at(t))
        for t in range(start_s, end_s + 1, step_s)
    ]


def _linear(t):
    return (t - 1000) // 10 * MiB


def _pubs(t):
    return (t - 1000) // 10


def _steady(samples, *, now_s=1310, warm_s=1000, status="ok"):
    return wb.steady_statistic(
        samples, now_ns=now_s * S,
        warm_admitted_ns=None if warm_s is None else warm_s * S,
        counter_status=status)


def _qualified(rate, mean=None):
    return wb.SteadyStatistic(
        status="qualified", rate_qualified=True, bytes_per_minute=rate,
        publication_qualified=mean is not None,
        mean_bytes_per_publication=mean)


# ── steady-state statistic ────────────────────────────────────────────────

def test_a_covered_window_reports_rate_and_mean_per_publication():
    stat = _steady(_samples(1000, 1310, 10, bytes_at=_linear, pubs_at=_pubs))
    assert stat.status == "qualified"
    assert stat.window_seconds == 300.0
    assert stat.bytes_written == 30 * MiB
    assert stat.bytes_per_minute == 6 * MiB
    assert stat.publications == 30
    assert stat.mean_bytes_per_publication == MiB
    assert stat.rate_qualified and stat.publication_qualified
    assert stat.sample_count == 31


def test_cold_startup_is_not_a_steady_window():
    stat = _steady(_samples(1000, 1310, 10, bytes_at=_linear), warm_s=1100)
    assert (stat.status, stat.reasons) == ("insufficient", ("warming_up",))
    assert stat.bytes_written is None
    never = _steady(_samples(1000, 1310, 10, bytes_at=_linear), warm_s=None)
    assert never.reasons == ("warming_up",)


def test_a_gap_longer_than_a_minute_is_not_coverage():
    samples = [s for s in _samples(1000, 1310, 10, bytes_at=_linear)
               if not 1100 < s.t_ns // S < 1180]
    stat = _steady(samples)
    assert (stat.status, stat.reasons) == (
        "insufficient", ("insufficient_coverage",))


def test_a_window_needs_a_base_sample_at_its_start():
    samples = _samples(1080, 1310, 10, bytes_at=_linear)
    assert _steady(samples).reasons == ("insufficient_coverage",)


def test_five_samples_are_not_enough():
    samples = _samples(1010, 1250, 60, bytes_at=_linear)
    assert len(samples) == 5
    stat = _steady(samples)
    assert (stat.status, stat.reasons) == (
        "insufficient", ("insufficient_samples",))


def test_the_rate_is_evaluated_without_ten_publications():
    samples = _samples(1000, 1310, 10, bytes_at=_linear,
                       pubs_at=lambda t: min(9, (t - 1000) // 10))
    stat = _steady(samples)
    assert stat.status == "qualified" and stat.rate_qualified
    assert stat.publications == 8
    assert not stat.publication_qualified


def test_no_publication_leaves_the_mean_null():
    stat = _steady(_samples(1000, 1310, 10, bytes_at=_linear))
    assert stat.publications == 0
    assert stat.mean_bytes_per_publication is None


def test_an_unavailable_counter_is_never_a_number():
    stat = _steady(_samples(1000, 1310, 10, bytes_at=_linear),
                   status="unsupported_platform")
    assert (stat.status, stat.reasons) == (
        "unavailable", ("unsupported_platform",))
    assert stat.bytes_written is None and stat.bytes_per_minute is None


def test_an_invalid_sample_inside_the_window_is_insufficient():
    samples = _samples(1000, 1310, 10, bytes_at=_linear)
    samples[15] = wb.CounterSample(samples[15].t_ns, None, 0)
    assert _steady(samples).reasons == ("invalid_samples",)


def test_a_decreasing_counter_is_a_reset():
    samples = _samples(1000, 1310, 10, bytes_at=_linear)
    samples[20] = wb.CounterSample(samples[20].t_ns, 0, 0)
    stat = _steady(samples)
    assert (stat.status, stat.reasons) == ("unavailable", ("counter_reset",))


# ── limits and caps ───────────────────────────────────────────────────────

def test_the_versioned_limits_never_exceed_the_caps():
    assert wb.CAP_BYTES_PER_MINUTE == 16 * MiB
    assert wb.CAP_BYTES_PER_PUBLICATION == 8 * MiB
    assert wb.LIMITS.bytes_per_minute <= wb.CAP_BYTES_PER_MINUTE
    assert wb.LIMITS.bytes_per_publication <= wb.CAP_BYTES_PER_PUBLICATION
    assert wb.LIMITS.policy_version == wb.POLICY_VERSION


@pytest.mark.parametrize("per_minute, per_publication", [
    (16 * MiB + 1, 8 * MiB), (16 * MiB, 8 * MiB + 1), (0, 8 * MiB)])
def test_a_limit_above_a_cap_is_refused(per_minute, per_publication):
    with pytest.raises(ValueError):
        wb.validate_limits(wb.BudgetLimits(2, per_minute, per_publication))


# ── hysteresis ────────────────────────────────────────────────────────────

def test_over_needs_two_exceeding_evaluations_a_minute_apart():
    limits = wb.LIMITS
    hot = _qualified(limits.bytes_per_minute + 1)
    state = wb.advance(wb.HysteresisState(), hot, limits, 0)
    assert (state.verdict, state.pending) == ("ok", "over")
    state = wb.advance(state, hot, limits, 30 * S)
    assert state.verdict == "ok", "30 s is not a minute"
    state = wb.advance(state, hot, limits, 60 * S)
    assert (state.verdict, state.pending) == ("over", None)


def test_a_cool_evaluation_cancels_a_pending_over():
    limits = wb.LIMITS
    hot = _qualified(limits.bytes_per_minute + 1)
    cool = _qualified(limits.bytes_per_minute // 2)
    state = wb.advance(wb.HysteresisState(), hot, limits, 0)
    state = wb.advance(state, cool, limits, 30 * S)
    assert (state.verdict, state.pending) == ("ok", None)
    state = wb.advance(state, hot, limits, 61 * S)
    assert state.verdict == "ok", "the spacing restarts at the new candidate"


def test_the_per_publication_statistic_alone_can_turn_the_verdict():
    limits = wb.LIMITS
    hot = _qualified(1 * MiB, mean=limits.bytes_per_publication + 1)
    state = wb.advance(wb.HysteresisState(), hot, limits, 0)
    state = wb.advance(state, hot, limits, 60 * S)
    assert state.verdict == "over"
    verdict, reasons = wb.steady_verdict(hot, state, limits)
    assert verdict == "over" and "publication_over_limit" in reasons


def test_ok_returns_only_below_eighty_percent_twice():
    limits = wb.LIMITS
    state = wb.HysteresisState(verdict="over")
    warm = _qualified(int(limits.bytes_per_minute * 0.85))
    state = wb.advance(state, warm, limits, 0)
    assert (state.verdict, state.pending) == ("over", None)
    cool = _qualified(int(limits.bytes_per_minute * 0.79))
    state = wb.advance(state, cool, limits, 10 * S)
    assert (state.verdict, state.pending) == ("over", "ok")
    state = wb.advance(state, cool, limits, 70 * S)
    assert state.verdict == "ok"


def test_an_insufficient_evaluation_does_not_move_the_state():
    limits = wb.LIMITS
    pending = wb.HysteresisState(verdict="ok", pending="over", since_ns=0)
    thin = wb.SteadyStatistic(status="insufficient",
                              reasons=("insufficient_samples",))
    assert wb.advance(pending, thin, limits, 90 * S) == pending


# ── operator wording (§5.7) ───────────────────────────────────────────────

def test_a_size_in_gib_carries_the_approved_precision():
    """#901 Amendment 19 PR-12: §5.7 states GiB to three significant figures
    (`allowance 5.98 GiB`, `charged 7.9 GiB`), trailing zeros dropped as
    `format_mib` drops them from a whole number. One decimal rounded the
    allowance of 6,122 MiB up to `6.0 GiB`."""
    assert wb.format_size(6122 * MiB) == "5.98 GiB"
    assert wb.format_size(6134 * MiB) == "5.99 GiB"
    assert wb.format_size(9600 * MiB) == "9.38 GiB"
    assert wb.format_size(GiB) == "1 GiB"
    assert wb.format_size(int(1.5 * GiB)) == "1.5 GiB"
    assert wb.format_size(int(9.996 * GiB)) == "10 GiB"
    assert wb.format_size(int(12.34 * GiB)) == "12.3 GiB"
    assert wb.format_size(int(99.96 * GiB)) == "100 GiB"
    assert wb.format_size(150 * GiB) == "150 GiB"
    assert wb.format_size(GiB - 1) == "1024 MiB"


def test_the_wording_formatters_reproduce_the_approved_examples():
    assert wb.format_mib(16 * MiB) == "16 MiB"
    assert wb.format_mib(int(3.2 * MiB)) == "3.2 MiB"
    assert wb.format_mib(int(12.3 * MiB)) == "12.3 MiB"
    assert wb.format_mib(412 * MiB) == "412 MiB"
    assert wb.format_mib(int(0.9 * MiB)) == "0.9 MiB"
    assert wb.format_size(250 * MiB) == "250 MiB"
    assert wb.format_size(int(7.9 * GiB)) == "7.9 GiB"
    assert wb.format_size(4 * MiB * 1469 + 250 * MiB) == "5.98 GiB"
    assert wb.format_window_ms(300.0) == "5m 00s"
