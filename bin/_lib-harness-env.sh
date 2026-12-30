#!/usr/bin/env bash
# Shared harness environment preamble (dev-instance isolation, 2026-05-26).
#
# Sourced by EVERY bin/cctally-*-test harness — directly (standalone
# harnesses) or transitively (bin/_lib-fixture-harness.sh sources it).
# Exports the suppressor that forces _cctally_core's dev-checkout
# auto-detect OFF, so a harness running bin/cctally from this git
# checkout resolves the PROD data-dir layout under its fake HOME
# (…/cctally), not the dev layout (…/cctally-dev). Without it, every
# harness would relocate its data dir and its golden diff would fail.
#
# Coverage is enforced by tests/test_harness_dev_autodetect_coverage.py.
export CCTALLY_DISABLE_DEV_AUTODETECT=1

# Fixture commands run against short-lived fake HOME directories. Suppress
# post-command update and telemetry workers centrally: both are detached, so a
# harness can otherwise remove its scratch tree while a worker is still
# creating marker files or SQLite sidecars inside it. That race presents as
# intermittent `disk I/O error` / `Directory not empty` failures under CI
# parallelism. The flag gates the post-command hook only; update/telemetry
# command handlers and doctor state resolution remain testable directly.
export CCTALLY_DISABLE_UPDATE_CHECK=1

# #496 S6: the artifact-retention sweep is the THIRD detached post-command
# worker, and the paragraph above applies to it verbatim — it writes an
# admission marker, a daily stamp and a log into the data directory after the
# command it followed has already exited. `bin/cctally-rederive-test`
# fingerprints the WHOLE data directory before and after a no-op apply and
# requires byte equality, so an asynchronous writer makes that assertion
# unmeetable; it failed on every run once ordinary mutating commands began
# scheduling sweeps. The flag gates the post-command admission hook only, so
# `cctally db prune`, the worker entry point and the admission predicate all
# stay directly testable — and they are, in tests/test_retention_worker.py.
export CCTALLY_DISABLE_RETENTION_SWEEP=1

# #1185: no harness may price from a fetched pack or reach its host, also when
# it runs a copy of cctally without a .git folder. Off means the prices built
# into this version, so every golden stays byte-identical.
export CCTALLY_DISABLE_PRICING_UPDATES=1

# #965: conversation transcript retention is measured against the wall clock,
# and fixtures carry fixed dates, so a harness rebuilding a conversation store
# from them would start deleting its own corpus once the fixtures turn 90 days
# old. Checkout code with no explicit `conversation.retention_days` resolves
# the operational window to 0 while this is exactly 1; installed code ignores
# it. Enforced by tests/test_harness_dev_autodetect_coverage.py; see
# docs/fixtures-gotchas.md, "Conversation retention is off in test
# environments (#965)".
export CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF=1

# #789 CR11: with FSEvents available every one-shot command catches up for up
# to 1 s and seeds the shared-discovery registry (and a baseline ack) in its
# data dir. Goldens must stay byte-identical and deterministic, and the LAN
# runners' streams start but deliver no events, so harnesses keep today's
# path. Discovery is tested in pytest against the fake event source.
export CCTALLY_DISCOVERY_MECHANISM=unavailable

# Issue #108: cctally now honors $CODEX_HOME. Neutralize a dev's exported
# value so it can't leak into codex-* goldens (the codex harnesses pin HOME
# to a fake tree whose .codex/sessions the fixtures populate).
unset CODEX_HOME

# Anonymous install-count telemetry (spec 2026-07-07): the `doctor` report
# now carries a telemetry-state line whose resolved reason reads these env
# opt-outs. Neutralize a dev's exported values so a maintainer with
# DO_NOT_TRACK / CCTALLY_DISABLE_TELEMETRY set in their shell regenerates the
# same goldens CI produces (both resolve to "enabled" under the suppressed
# dev-checkout, since the harness also forces CCTALLY_DISABLE_DEV_AUTODETECT).
unset DO_NOT_TRACK
unset CCTALLY_DISABLE_TELEMETRY

# PHYSICAL containment, replacing a textual one (#784).
#
# Two callers used to ask the same question with the same three string arms —
# `"$tmp_root"/*`, `/private"$tmp_root"/*` and `"${tmp_root#/private}"/*` — and
# a string comparison answers a question about spelling rather than about the
# file a path reaches. Both of the following satisfy the first arm character
# for character and name the committed fixture tree:
#
#   $TMPDIR/../../<repo>/tests/fixtures/source-aware      (a traversal)
#   $TMPDIR/corpus -> <repo>/tests/fixtures/source-aware  (a symlink)
#
# Measured on the pre-fix tree, the planted-artifact hook accepted both and the
# harness then reported `passed: 190   failed: 0` having compared the committed
# corpus against itself.
#
# Both sides are resolved through `os.path.realpath`, so the `/private` arms are
# no longer needed either: macOS resolves `/var/folders/...` to
# `/private/var/folders/...` on both sides at once. A candidate that does not
# exist yet still resolves — `realpath` follows the symlinks that do exist and
# appends the rest — which is what the staging destination needs.
#
# Exit 0 = the candidate resolves under the resolved temp root. Every non-zero
# status is a refusal, and BOTH callers read it as one: each writes `if !
# _harness_realpath_under_tmpdir "$dest"`, so the status is boolean in
# practice. The two non-zero values are kept because they distinguish two
# genuinely different situations for anyone reading a trace — 1 = the
# candidate resolves outside the root; 2 = the question could not be asked,
# because the candidate is empty or the temp root is empty or `/`, either of
# which would make every path "contained" — but no caller branches on them and
# none needs to, since the refusal is the same either way (#769 S4).
_harness_realpath_under_tmpdir () {   # $1 = candidate path
    local candidate=${1:-} tmp_root
    [ -n "$candidate" ] || return 2
    tmp_root=${TMPDIR:-/tmp}
    tmp_root=${tmp_root%/}
    case "$tmp_root" in
        ""|/) return 2 ;;
    esac
    # Through the environment rather than argv, so a candidate beginning with a
    # dash or carrying a quote cannot be read as an option or reparsed.
    _HARNESS_TMP_ROOT="$tmp_root" _HARNESS_CANDIDATE="$candidate" python3 -c '
import os
import sys

root = os.path.realpath(os.environ["_HARNESS_TMP_ROOT"])
if not root.startswith("/") or root == "/":
    sys.exit(2)
candidate = os.path.realpath(os.environ["_HARNESS_CANDIDATE"])
sys.exit(0 if candidate.startswith(root + os.sep) else 1)
'
}

# Stage a committed fixture tree into scratch, then rebuild its generated inputs
# THERE, so a test run never writes into the tracked tree (#529 S3, Task 15).
#
# The committed tree is COPIED first because the goldens live beside the
# generated inputs inside each scenario directory: the harness needs one root
# holding both, and the builder owns only half of it. After the copy the builder
# runs with `--out`, overwriting exactly its own outputs in the copy, so the
# harness reads the same layout it always did and only the root moved.
#
# Returns the builder's exit code, so an existing `|| { echo FAIL; exit 1; }`
# guard at the call site keeps working unchanged.
stage_fixtures_out_of_tree () {   # $1 = fixture name, $2 = destination root
    local name=${1:-} dest=${2:-} repo committed builder tmp_root
    # Both refusals below exist because of the `rm -rf "$dest"` further down.
    #
    # An empty destination is reachable: harnesses run `set -uo pipefail`
    # WITHOUT `-e`, so a failed `mktemp -d` leaves FIXTURE_STAGE set to the
    # empty string, `set -u` does not fire because the variable IS set, and
    # "$FIXTURE_STAGE/doctor" expands to "/doctor".
    #
    # A destination outside the process temp root is reachable too, and it is
    # the in-place rebuild this staging helper exists to end: passing
    # "$REPO_ROOT/tests/fixtures/doctor" here rebuilds the committed tree in
    # place while satisfying every static check that the harness calls the
    # staging helper at all.
    if [ -z "$dest" ]; then
        echo "FAIL: fixture tree: empty path, refuses to run" >&2
        return 2
    fi
    tmp_root=${TMPDIR:-/tmp}
    tmp_root=${tmp_root%/}
    if ! _harness_realpath_under_tmpdir "$dest"; then
        echo "FAIL: fixture path $dest not under temp $tmp_root" >&2
        return 2
    fi
    repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
    committed="$repo/tests/fixtures/$name"
    builder="$repo/bin/build-$name-fixtures.py"
    rm -rf "$dest"
    mkdir -p "$(dirname "$dest")"
    if [ -d "$committed" ]; then
        # -p, because the doctor fixtures carry a deliberate 0755 and a plain
        # copy would apply the umask instead.
        cp -Rp "$committed" "$dest" || return 1
    else
        mkdir -p "$dest" || return 1
    fi
    python3 "$builder" --out "$dest" >/dev/null
}
