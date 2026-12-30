"""The arguments of the full run's pytest legs. Stdlib only.

SERIAL names the tests that never run under xdist. `pytest_legs` builds the
arguments of the two legs, without the interpreter prefix: the bulk leg runs
`tests/` under xdist minus every serial entry the tree has, and the serial leg
runs those entries without xdist. An empty list means the caller omits the leg.
"""
from __future__ import annotations

from pathlib import Path

# Entries may name mirror-private tests; a tree without a file skips its entry.
# Empty since #1249: no retained test needs a leg of its own.
SERIAL: tuple[str, ...] = ()

COMMON: tuple[str, ...] = ('-q', '-rfE', '-p', 'no:cacheprovider')


def _xdist(jobs: int) -> list[str]:
    # tests/_xdist_recovery.py corrects loadgroup's worker-death handling and
    # makes an unrecoverable death a classified failure (#1086).
    return ['-n', str(jobs), '--dist', 'loadgroup', '-p', 'tests._xdist_recovery'] if jobs else []


def pytest_legs(repo: Path, *, jobs: int) -> tuple[list[str], list[str]]:
    """(bulk_argv, serial_argv) for `python3 -m pytest`; [] omits a leg.

    ``jobs`` is the bulk leg's xdist worker count, 0 for none (pytest-xdist
    absent). This is the full run over ``repo``'s tests/.
    """
    present = [s for s in SERIAL if (Path(repo) / s.split('::')[0]).is_file()]
    excluded = [f'--ignore={s}' if '::' not in s else f'--deselect={s}' for s in present]
    return ([*COMMON, *_xdist(jobs), *excluded, 'tests/'],
            [*COMMON, *present] if present else [])
