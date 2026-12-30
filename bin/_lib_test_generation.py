"""The aggregator-owner environment family (#966(c)).

bin/cctally-test-all classifies every control variable it or its contract
library reads as owner-only or deliberately inherited. Owner-only variables
describe ONE invocation and are removed at every boundary that could hand them
to another run: the aggregator's harness and pytest launch boundaries, the root
conftest's import and every nested-aggregator environment builder.

Stdlib only and Python 3.9-parseable.
"""
from __future__ import annotations

#: Owner-only: they describe ONE bin/cctally-test-all invocation (its outcome
#: record, detail and export files, and its run id).
OWNER_ONLY_PREFIXES = ("CCTALLY_TEST_ALL_",)
OWNER_ONLY_NAMES = frozenset({"CCTALLY_TEST_RUN_ID"})
#: Deliberately inherited. A new control variable is added to one of the two
#: sets, and tests/test_owner_environment.py fails until it is.
DELIBERATELY_INHERITED = frozenset({
    # execution policy
    "CCTALLY_AGENTMEM_TEST_POLICY", "CCTALLY_AUTHORITATIVE_RUN", "CCTALLY_DOCTOR_REGENERATE",
    "CCTALLY_PYTEST_TIMEOUT", "CCTALLY_REMOTE_EXEC",
    # golden regeneration switches (CONTRACT_REGENERATION_VARIABLES in
    # bin/_lib-test-contract.sh): admission must SEE one to refuse it, and a
    # local run that sets one deliberately must reach the harness that reads it.
    "CCTALLY_MIGRATIONS_REGENERATE", "CCTALLY_PRICING_CHECK_REGENERATE",
    "CCTALLY_REGEN_GOLDENS", "CCTALLY_SETUP_REGENERATE", "CCTALLY_UPDATE_TEST_REGEN",
    # #965's test retention switch (bin/_cctally_config.py, bin/_lib_test_isolation.py):
    # the aggregator and every harness export it, and the isolation layer
    # refuses a covered launch that lacks it, so every child must inherit it.
    "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF",
    # parallelism
    "CCTALLY_TEST_JOBS", "CCTALLY_RELEASE_TEST_JOBS", "CCTALLY_OUTER_JOBS",
    "CCTALLY_INNER_JOBS", "CCTALLY_PYTEST_JOBS",
    # supervision: the runner supervisor's run directory, which a private-tree
    # Darwin run requires to contain TMPDIR
    "CCTALLY_RUNNER_RUN_DIR",
    # isolation
    "CCTALLY_DISABLE_DEV_AUTODETECT",
    # a leg's own output channel
    "CCTALLY_DURATIONS_PATH",
})


def is_owner_only(name):
    return name in OWNER_ONLY_NAMES or name.startswith(OWNER_ONLY_PREFIXES)


def scrub_owner_env(env):
    """Remove every owner-only variable from ``env`` in place (``os.environ``
    included) and return it. Apply BEFORE a caller's explicit overrides."""
    for name in [n for n in env if is_owner_only(n)]:
        del env[name]
    return env
