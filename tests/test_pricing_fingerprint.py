"""The recorded pricing date of a store: how one read of it is interpreted.

An index of transcripts keeps the cost of a conversation. An older process
must not write its prices over those of a newer one, and a read of the
recorded date that failed is no permission (#705, #728). What the index does
with it is tested in `test_transcript_ingest.py`.
"""
import dataclasses
import datetime as dt
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))

import _lib_pricing as pricing  # noqa: E402


# --- #728: four states, because a failed READ is not an empty store ---------
# A locked store that reads as a fresh one lets every writer authorize itself
# over it. The observation type separates them, and separates a recorded value
# that does not parse from a recorded value that does.

_PROCESS_DATE = dt.date(2026, 9, 5)


def _obs(kind):
    return {
        "absent": lambda: pricing.classify_pricing_fingerprint(
            found=False, raw=None, error_kind=None),
        "empty": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="", error_kind=None),
        "present_older": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="2026-08-25", error_kind=None),
        "present_equal": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="2026-09-05", error_kind=None),
        "present_newer": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="2026-09-30", error_kind=None),
        "malformed": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="not-a-date", error_kind=None),
        "degraded": lambda: pricing.classify_pricing_fingerprint(
            found=False, raw=None, error_kind="locked"),
    }[kind]()


@pytest.mark.parametrize("kind,expect", [
    ("absent", True),
    ("present_newer", False),
    ("malformed", False),
])
def test_may_write_materialized_cost(kind, expect):
    assert pricing.may_write_materialized_cost(
        _obs(kind), _PROCESS_DATE) is expect


def test_degraded_is_not_absent():
    """The load-bearing distinction. Both carry no value; only one is safe."""
    degraded = pricing.classify_pricing_fingerprint(
        found=False, raw=None, error_kind="locked")
    absent = pricing.classify_pricing_fingerprint(
        found=False, raw=None, error_kind=None)
    assert degraded.state == "degraded"
    assert degraded.error_kind == "locked"
    assert absent.state == "absent"
    assert absent.error_kind is None
    assert pricing.may_write_materialized_cost(degraded, _PROCESS_DATE) is False
    assert pricing.may_write_materialized_cost(absent, _PROCESS_DATE) is True


def test_unparseable_present_is_malformed_not_present():
    """`PRESENT(parsed_date, raw)` cannot also represent an unparseable value:
    a `parsed_date` of None inside a `present` observation would compare
    against the process date and raise, or be read as absent."""
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="not-a-date", error_kind=None)
    assert obs.state == "malformed"
    assert obs.parsed_date is None
    assert obs.raw == "not-a-date"


def test_a_degraded_read_keeps_its_raw_and_error_kind():
    """An error_kind always wins, even when the read returned something.

    A partially-completed read is not evidence about the store, so classifying
    it by its value would be reading a torn observation as a settled one."""
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind="locked")
    assert obs.state == "degraded"
    assert obs.parsed_date is None
    assert obs.error_kind == "locked"


def test_present_parses_through_the_one_date_parser():
    """`parse_pricing_fingerprint` stays the sole parser; the classifier must
    not grow a second `date.fromisoformat` that can drift from it."""
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind=None)
    assert obs.state == "present"
    assert obs.parsed_date == pricing.parse_pricing_fingerprint("2026-08-25")


def test_an_unorderable_process_date_refuses():
    """Fails closed on BOTH sides. A process whose own snapshot date cannot be
    ordered may not write, exactly as an unorderable stored value refuses."""
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind=None)
    assert pricing.may_write_materialized_cost(obs, "not-a-date") is False
    assert pricing.may_write_materialized_cost(obs, None) is False
    assert pricing.may_write_materialized_cost(obs, "2026-09-05") is True


def test_the_pricing_leaf_still_loads_under_a_bare_exec():
    """`_lib_pricing.py` must import when executed under a private name that
    is never registered in `sys.modules`.

    Several test modules load it exactly that way. Under
    `from __future__ import annotations` every field annotation is a string,
    and `dataclasses` resolves a string annotation through
    `sys.modules.get(cls.__module__).__dict__` while building the class — which
    is None for such a load, so a `@dataclasses.dataclass` in this file raises
    `AttributeError` at import and takes every one of those modules down at
    COLLECTION time, before any test of theirs runs.
    """
    import importlib.util
    path = pathlib.Path(__file__).resolve().parents[1] / "bin" / "_lib_pricing.py"
    spec = importlib.util.spec_from_file_location(
        "_pricing_leaf_bare_exec_probe", path)
    module = importlib.util.module_from_spec(spec)
    assert "_pricing_leaf_bare_exec_probe" not in sys.modules
    spec.loader.exec_module(module)
    obs = module.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind=None)
    assert obs.state == "present"


def test_the_observation_is_immutable():
    """A frozen record, so a consumer cannot downgrade a degraded read to an
    absent one by assignment."""
    obs = pricing.classify_pricing_fingerprint(
        found=False, raw=None, error_kind="locked")
    with pytest.raises(dataclasses.FrozenInstanceError):
        obs.state = "absent"
