"""The one shell-target classifier (#1134).

`bin/cctally-shellcheck` discovers its shell estate with it, and the quick
gate's selector (`bin/_lib_quick_gate.py`) uses it to decide whether a changed
`bin/` blob needs the ShellCheck check, so the two can never disagree about
what is shell. Stdlib only; never imported by the installed CLI.
"""
from __future__ import annotations

import os
from pathlib import PurePosixPath

_SHELLS = {"bash", "sh", "dash", "ksh", "zsh"}


def dialect(name: str, first_line: str) -> str:
    """'sh', 'bash' or '' (not shell) for a file called `name` whose first
    line (at most 512 bytes, decoded) is `first_line`: a `.sh` suffix, or a
    shebang naming bash, sh, dash, ksh or zsh. The dialect comes from the last
    such shebang token; a `.sh` file without one is bash."""
    shebang = first_line.strip() if first_line.startswith("#!") else ""
    tokens = shebang.replace("#!", "").split()
    if PurePosixPath(name).suffix != ".sh" and not any(os.path.basename(t) in _SHELLS for t in tokens):
        return ""
    for token in reversed(tokens):
        if os.path.basename(token) in {"sh", "dash"}:
            return "sh"
        if os.path.basename(token) in {"bash", "ksh", "zsh"}:
            return "bash"
    return "bash"
