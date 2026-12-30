"""Pure kernel: alert-axis descriptors + registry + shared severity policy.

Single source of truth for axis *metadata* — id, chip/title labels (kept
byte-identical with dashboard/web/src/lib/alertAxis.ts), the milestone-table
name used by the dashboard envelope, and the axis-uniform severity policy
(info <90 / warn 90-99 / critical >=100). This kernel does NOT own the write/transaction path:
each axis keeps its own detect-and-arm code in bin/_cctally_record.py. The
descriptor is the metadata/render contract, not the write engine.

Stdlib-only, no I/O at import time. bin/cctally re-exports the public symbols.
Spec: docs/superpowers/specs/2026-06-01-alerts-axis-registry-projected-pace-design.md
"""
from __future__ import annotations

from dataclasses import dataclass

# Severity bands (Phase B): info < warn floor <= warn < critical floor <= critical.
# The top tier means "hit the ceiling" (100% weekly = rate-limited, budget 100% =
# over). Maps onto notify-send's low/normal/critical urgency levels.
_SEVERITY_WARN_FLOOR = 90
_SEVERITY_CRITICAL_FLOOR = 100


def severity_for(threshold: int) -> str:
    """Map a crossed integer threshold to a 3-tier severity
    ('info' | 'warn' | 'critical'). Axis-uniform; the single authority kept
    byte-identical with dashboard/web/src/lib/alertAxis.ts::alertSeverity."""
    t = int(threshold)
    if t >= _SEVERITY_CRITICAL_FLOOR:
        return "critical"
    if t >= _SEVERITY_WARN_FLOOR:
        return "warn"
    return "info"


@dataclass(frozen=True)
class AlertAxisDescriptor:
    """Axis-agnostic metadata shared by the record path + dashboard envelope."""

    id: str            # 'weekly' | 'five_hour' | 'budget' | 'projected' | 'project_budget' | 'codex_budget'
    chip_label: str    # SHOUT form, byte-identical with alertAxis.ts AXIS_CHIP_LABEL
    title_label: str   # sentence-case form, byte-identical with AXIS_TITLE_LABEL
    milestone_table: str  # SQLite table the dashboard envelope SELECTs from
    vendor: "str | None" = None  # 'claude'|'codex' for budget-family axes; None otherwise (#143)


AXIS_REGISTRY: "tuple[AlertAxisDescriptor, ...]" = (
    AlertAxisDescriptor("weekly", "WEEKLY", "Weekly", "percent_milestones"),
    AlertAxisDescriptor("five_hour", "5H-BLOCK", "5h-block", "five_hour_milestones"),
    AlertAxisDescriptor("budget", "BUDGET", "Budget", "budget_milestones", vendor="claude"),
    AlertAxisDescriptor("projected", "PROJECTED", "Projected", "projected_milestones"),
    # Per-project weekly budget alerts (issue #19 / #121). Distinct "PROJECT"
    # chip vs the global "BUDGET" chip; its own forward-only table.
    AlertAxisDescriptor(
        "project_budget", "PROJECT", "Project budget", "project_budget_milestones"
    ),
    # Per-vendor Codex budget alerts (calendar-period; calendar-period-codex-budgets
    # feature). #556 S3 §4.3: the chip reads "BUDGET", the same as the Claude
    # budget axis, because it names the METRIC. Attribution is the row's source
    # chip, which under All reads "Codex" — a chip reading "CODEX" beside a
    # source chip reading "Codex" said the same thing twice and named neither
    # the metric nor anything the source chip did not already say. The two
    # BUDGET chips stay visually distinct through `chip--codex_budget`, which
    # keeps its own colour. As of #143 it shares the unified vendor-tagged
    # `budget_milestones` table with the Claude `budget` axis; the envelope
    # mapper's `WHERE vendor=?` filter does the row-level split (keyed on the
    # resolved period-window start instant period_start_at, threshold).
    AlertAxisDescriptor(
        "codex_budget", "BUDGET", "Codex budget", "budget_milestones", vendor="codex"
    ),
)

AXIS_BY_ID: "dict[str, AlertAxisDescriptor]" = {d.id: d for d in AXIS_REGISTRY}

# Durable notifier-only quota thresholds deliberately do not participate in
# the dashboard envelope. Keep their metadata available to backend callers
# without expanding the complete Python↔TypeScript dashboard registry.
BACKEND_ONLY_AXIS_REGISTRY: "tuple[AlertAxisDescriptor, ...]" = (
    AlertAxisDescriptor("quota", "QUOTA", "Quota", "quota_threshold_events"),
    # #1145 S2 §6.12: the vendor-wide Antigravity budget ladder. Its rows
    # share `budget_milestones` (vendor='antigravity', account_key='*'). They
    # reach the dashboard in the Antigravity source's own alert list (#1146),
    # which names this axis itself, and never the shared list or the TUI.
    AlertAxisDescriptor(
        "antigravity_budget", "BUDGET", "Antigravity budget", "budget_milestones",
        vendor="antigravity",
    ),
)

BACKEND_ONLY_AXIS_BY_ID: "dict[str, AlertAxisDescriptor]" = {
    d.id: d for d in BACKEND_ONLY_AXIS_REGISTRY
}
