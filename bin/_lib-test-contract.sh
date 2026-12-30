#!/usr/bin/env bash
# The variables that make a harness rewrite its goldens instead of comparing
# against them. A run with one of them set would test nothing, so
# bin/cctally-test-all and the remote runner's client refuse to start.
#
# Both read this file as text: one name per line, no expansion. Nothing
# sources it. PUBLIC: published to the mirror by the `bin/_lib-*` glob.

# ShellCheck: nothing sources this file, so the variable looks unused.
# shellcheck disable=SC2034
CONTRACT_REGENERATION_VARIABLES='CCTALLY_REGEN_GOLDENS
REGEN
HARNESS_REGEN
CCTALLY_DOCTOR_REGENERATE
CCTALLY_MIGRATIONS_REGENERATE
CCTALLY_SETUP_REGENERATE
CCTALLY_PRICING_CHECK_REGENERATE
CCTALLY_UPDATE_TEST_REGEN'
