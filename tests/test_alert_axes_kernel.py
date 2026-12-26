import importlib.util
import pathlib
import sys

import pytest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"


def _load(name):
    # Mirror the repo's canonical kernel loader (tests/test_budget.py):
    # register in sys.modules BEFORE exec so the @dataclass
    # sys.modules[cls.__module__] introspection resolves on Python 3.14.
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader(name, str(BIN / f"{name}.py"))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    """``_load`` clobbers ``sys.modules[name]`` with a fresh instance (needed
    for the ``@dataclass`` introspection during exec). Restore afterwards so a
    clobbered sibling never leaks into the shared module cache and pollutes
    later tests under a single-process (non-xdist) run. ``_lib_alert_axes`` is
    pure (no path constants) so the risk here is lower than the ``_cctally_core``
    case, but the discipline is uniform."""
    saved = dict(sys.modules)
    yield
    for name in list(sys.modules):
        if name not in saved:
            del sys.modules[name]
    for name, mod in saved.items():
        if sys.modules.get(name) is not mod:
            sys.modules[name] = mod


def test_dashboard_registry_has_six_mapped_axes_and_quota_is_backend_only():
    m = _load("_lib_alert_axes")
    assert [d.id for d in m.AXIS_REGISTRY] == [
        "weekly", "five_hour", "budget", "projected", "project_budget",
        "codex_budget",
    ]
    assert [d.id for d in m.BACKEND_ONLY_AXIS_REGISTRY] == [
        "quota", "antigravity_budget"]
    assert "quota" not in m.AXIS_BY_ID
    assert "antigravity_budget" not in m.AXIS_BY_ID
    quota = m.BACKEND_ONLY_AXIS_BY_ID["quota"]
    assert quota.chip_label == "QUOTA"
    assert quota.milestone_table == "quota_threshold_events"
    # #1145 S2 §6.12: the vendor-wide Antigravity ladder shares the unified
    # budget table and stays out of the dashboard registry.
    budget = m.BACKEND_ONLY_AXIS_BY_ID["antigravity_budget"]
    assert budget.milestone_table == "budget_milestones"
    assert budget.vendor == "antigravity"


def test_severity_for_three_tier_bands():
    m = _load("_lib_alert_axes")
    assert m.severity_for(0) == "info"
    assert m.severity_for(89) == "info"
    assert m.severity_for(90) == "warn"
    assert m.severity_for(95) == "warn"
    assert m.severity_for(99) == "warn"      # non-vacuity: just below the floor
    assert m.severity_for(100) == "critical" # the >=100 floor
    assert m.severity_for(150) == "critical"


def test_descriptor_exposes_chip_and_table_metadata():
    m = _load("_lib_alert_axes")
    by_id = {d.id: d for d in m.AXIS_REGISTRY}
    assert by_id["weekly"].chip_label == "WEEKLY"
    assert by_id["five_hour"].chip_label == "5H-BLOCK"
    assert by_id["budget"].chip_label == "BUDGET"
    assert by_id["projected"].chip_label == "PROJECTED"
    assert by_id["budget"].milestone_table == "budget_milestones"
    assert by_id["projected"].milestone_table == "projected_milestones"
    assert by_id["budget"].vendor == "claude"
    assert by_id["codex_budget"].vendor == "codex"
    for ax in ("weekly", "five_hour", "projected", "project_budget"):
        assert by_id[ax].vendor is None


def test_project_budget_axis_registered():
    """The per-project budget axis (5th) is registered with the PROJECT chip,
    its own milestone table, and the axis-uniform 3-tier severity policy."""
    m = _load("_lib_alert_axes")
    by_id = {d.id: d for d in m.AXIS_REGISTRY}
    assert by_id["project_budget"].chip_label == "PROJECT"
    assert by_id["project_budget"].title_label == "Project budget"
    assert by_id["project_budget"].milestone_table == "project_budget_milestones"
    # Severity reuses the shared 3-tier policy unchanged.
    assert m.severity_for(89) == "info"
    assert m.severity_for(90) == "warn"
    assert m.severity_for(100) == "critical"


def test_codex_budget_axis_registered():
    """The per-vendor Codex budget axis (6th) is registered with the CODEX
    chip, its own milestone table, and the axis-uniform 3-tier severity policy.

    NOTE: the cross-language Python↔alertAxis.ts chip parity for this axis is
    completed in Task 4 (the TS side gains `codex_budget` there). This task
    asserts only the Python-side descriptor shape; the chip-parity test
    (tests/test_alert_axes_chip_parity.py) deliberately scopes its equality to
    the TS-present axes until then so Task 3 commits green."""
    m = _load("_lib_alert_axes")
    by_id = {d.id: d for d in m.AXIS_REGISTRY}
    # #556 S3 §4.3: the chip names the METRIC, not the vendor — attribution
    # travels in the row's source chip, which under All reads "Codex".
    assert by_id["codex_budget"].chip_label == "BUDGET"
    assert by_id["codex_budget"].title_label == "Codex budget"
    assert by_id["codex_budget"].milestone_table == "budget_milestones"
    assert by_id["codex_budget"].vendor == "codex"
    # Severity reuses the shared 3-tier policy unchanged.
    assert m.severity_for(89) == "info"
    assert m.severity_for(90) == "warn"
    assert m.severity_for(100) == "critical"
