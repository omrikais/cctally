"""The ShellCheck harness's own exit split (#1134).

A ShellCheck infrastructure fault must never read as a product failure: the
quick gate maps the harness's exit 3 to `incomplete` and its exit 1 to
`failed`, so a runner whose pinned binary is missing or broken would bounce a
correct change if the harness reported that as a contract mismatch. This runs
the real harness as a subprocess (its exit status is a process contract) with
its real binary substituted through `SHELLCHECK_BIN`.

It lives in its own file, listed in the quick gate's `shellcheck` row, because
no other test file is selected when the checker or its harness changes.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / 'bin' / 'cctally-shellcheck-test'

# Reports the pinned version, delegates to the real binary for targets inside
# this repository (the harness's `real-tree` leg runs there and passes) and
# exits 2 for every other target, so only the synthetic real-binary legs see a
# ShellCheck process failure.
_DELEGATING = '''#!{python}
import os, sys
REAL = {real!r}
REPO = {repo!r}
if sys.argv[1:] == ['--version']:
    print('ShellCheck - shell script analysis tool')
    print('version: 0.11.0')
    sys.exit(0)
cwd = os.path.realpath(os.getcwd())
if cwd == REPO or cwd.startswith(REPO + os.sep):
    os.execv(REAL, [REAL] + sys.argv[1:])
sys.exit(2)
'''


def _real_shellcheck() -> str:
    real = shutil.which('shellcheck')
    assert real, 'the pinned shellcheck executable is absent from PATH (the harness needs it)'
    return os.path.realpath(real)


def _harness(tmp_path: Path, shellcheck: str) -> subprocess.CompletedProcess:
    scratch = tmp_path / 'tmp'
    scratch.mkdir(exist_ok=True)
    env = dict(os.environ, SHELLCHECK_BIN=shellcheck, TMPDIR=str(scratch))
    return subprocess.run([str(HARNESS)], cwd=REPO, env=env, capture_output=True, text=True, timeout=540)


@pytest.mark.parametrize('binary,expected', [('missing', 3), ('delegating', 3), ('real', 0)])
def test_shellcheck_harness_exit_split(tmp_path, binary, expected):
    """A missing binary and a binary that fails after its version check are
    infrastructure (exit 3), never a mismatch (exit 1); the real binary is
    clean (exit 0)."""
    real = _real_shellcheck()
    if binary == 'missing':
        shellcheck = str(tmp_path / 'absent-shellcheck')
    elif binary == 'delegating':
        fake = tmp_path / 'delegating-shellcheck'
        fake.write_text(_DELEGATING.format(python=sys.executable, real=real, repo=os.path.realpath(REPO)))
        fake.chmod(0o755)
        shellcheck = str(fake)
    else:
        shellcheck = real
    proc = _harness(tmp_path, shellcheck)
    assert proc.returncode == expected, proc.stdout + proc.stderr
