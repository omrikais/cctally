"""Invariant: every `_parse_cli_date_range` caller threads `now_utc`.

The helper's `now_utc` kwarg is the chokepoint that lets share-enabled
(and other) subcommands honor `CCTALLY_AS_OF` for the `range_end`
default when `--until` is unset. Issue #31: omitting it caused
`daily`/`monthly`/`session` share goldens to drift one day whenever
the host's wall-clock UTC date passed the pinned as-of, because
`generated_at` (via `_share_now_utc()`) honored the env hook but
`range_end` fell back to `dt.datetime.now()`.

Audit follow-up to that fix: every direct call site must pass
`now_utc=`. This AST-level invariant catches the next regression
the moment a new caller is added without threading the kwarg —
no fixture goldens or harness runs required.
"""
from __future__ import annotations

import ast
import pathlib


_BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
_SCRIPT_PATH = _BIN / "cctally"
_HELPER_NAME = "_parse_cli_date_range"

def test_helper_signature_accepts_now_utc():
    """Sanity: the helper itself still declares the `now_utc` kwarg.

    If someone renames or removes this kwarg, the threading-invariant
    assertion below would silently pass (zero callers, vacuous truth),
    so anchor the contract here first.
    """
    tree = ast.parse(_SCRIPT_PATH.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == _HELPER_NAME:
            kw_only_names = [a.arg for a in node.args.kwonlyargs]
            assert "now_utc" in kw_only_names, (
                f"_parse_cli_date_range no longer declares `now_utc` as a "
                f"kwarg-only parameter; the invariant test below is now "
                f"vacuous. Either restore the kwarg or rewrite this test."
            )
            return
    raise AssertionError(
        f"could not locate `def {_HELPER_NAME}` in {_SCRIPT_PATH}"
    )
