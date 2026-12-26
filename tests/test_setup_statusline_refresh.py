"""Setup-managed `statusLine.refreshInterval` (#311 spec D3).

Covers the three new setup helpers:
  - `_is_cctally_statusline_command` — the anchored recognizer (direct +
    wrapper forms) that decides whether a settings.json `statusLine.command`
    (or a legacy wrapper script it points at) runs `cctally statusline`.
  - `_classify_statusline_refresh` — the five-state classifier
    (unavailable/absent/foreign/present/missing) shared with doctor.
  - `_settings_merge_statusline_refresh_interval` — add-when-absent /
    never-mutate / never-remove.

Every path constant is pinned under a per-test tmp HOME via `redirect_paths`,
so wrapper-form file scans never touch the developer's real ~/.claude.
"""
import sys

import pytest

from conftest import load_script, redirect_paths

NPM_SHIM = "cctally-npm-shim.js"


@pytest.fixture
def app(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    return sys.modules["cctally"]


# ── constant ───────────────────────────────────────────────────────────


def test_default_interval_is_30(app):
    import _cctally_core

    assert _cctally_core.STATUSLINE_REFRESH_INTERVAL_DEFAULT == 30


# ── recognizer: direct forms ────────────────────────────────────────────


@pytest.mark.parametrize(
    "cmd",
    [
        "cctally statusline",
        "cctally statusline --config /some/path",
        "/Users/me/.local/bin/cctally statusline",
        "'/Users/My Name/.local/bin/cctally' statusline",
        "cctally claude statusline",
        "/opt/homebrew/bin/cctally claude statusline",
        "cctally-statusline",
        "/usr/local/bin/cctally-statusline",
        f"/usr/local/lib/node_modules/cctally/bin/{NPM_SHIM} statusline",
        "FOO=1 cctally statusline",
        "TZ=Etc/UTC BAR=x cctally statusline",
    ],
)
def test_recognizer_direct_positive(app, cmd):
    assert app._is_cctally_statusline_command(cmd) is True


@pytest.mark.parametrize(
    "cmd",
    [
        "",
        "   ",
        "cctally",                       # no subcommand
        "cctally forecast",              # wrong subcommand
        "cctally forecast --status-line",
        "ccusage statusline",            # foreign renderer
        "echo cctally statusline",       # anchored: echo is the command token
        "printf '%s' cctally statusline",
        "cat /home/u/.claude/statusline-command.sh",  # cat is not a shell
        'cctally statusline "',          # malformed shlex (unbalanced quote)
        "node other.js statusline",      # node + non-shim script
        123,                             # non-string
    ],
)
def test_recognizer_direct_negative(app, cmd):
    assert app._is_cctally_statusline_command(cmd) is False


# ── recognizer: wrapper forms (legacy-path script + correlated content) ──


def _seed_legacy_script(app, monkeypatch, tmp_path, content):
    """Write a legacy statusline wrapper at the pinned legacy path and point
    LEGACY_STATUSLINE_PATHS at it. HOME is already tmp_path (redirect_paths)
    so `~`/`$HOME` spellings expand to this same file."""
    path = tmp_path / ".claude" / "statusline-command.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    monkeypatch.setitem(sys.modules["cctally"].__dict__,
                        "LEGACY_STATUSLINE_PATHS", (path,))
    return path


def test_recognizer_wrapper_shell_prefixed(app, monkeypatch, tmp_path):
    path = _seed_legacy_script(app, monkeypatch, tmp_path,
                               '#!/bin/bash\nexec cctally statusline "$@"\n')
    assert app._is_cctally_statusline_command(f"bash {path}") is True
    assert app._is_cctally_statusline_command(f"sh {path}") is True


def test_recognizer_wrapper_bare_path(app, monkeypatch, tmp_path):
    path = _seed_legacy_script(app, monkeypatch, tmp_path,
                               '#!/bin/bash\nexec cctally statusline "$@"\n')
    assert app._is_cctally_statusline_command(str(path)) is True


def test_recognizer_wrapper_home_spellings(app, monkeypatch, tmp_path):
    _seed_legacy_script(app, monkeypatch, tmp_path,
                        '#!/bin/bash\nexec cctally statusline "$@"\n')
    rel = ".claude/statusline-command.sh"
    assert app._is_cctally_statusline_command(f"bash ~/{rel}") is True
    assert app._is_cctally_statusline_command(f"bash $HOME/{rel}") is True
    assert app._is_cctally_statusline_command(f"bash ${{HOME}}/{rel}") is True


def test_recognizer_wrapper_piped_invocation(app, monkeypatch, tmp_path):
    # Real wrappers commonly pipe input into cctally: `... | cctally statusline`.
    path = _seed_legacy_script(app, monkeypatch, tmp_path,
                               '#!/bin/bash\ninput=$(cat)\n'
                               'printf "%s" "$input" | cctally statusline\n')
    assert app._is_cctally_statusline_command(f"bash {path}") is True


def test_recognizer_wrapper_variable_indirection(app, monkeypatch, tmp_path):
    # The real wrapper's `command -v`-guarded `_cct_bin=cctally` + later
    # `"$_cct_bin" statusline` (Codex R2 F1 / R3 variable indirection).
    path = _seed_legacy_script(
        app, monkeypatch, tmp_path,
        '#!/bin/bash\n'
        'command -v cctally >/dev/null 2>&1 && _cct_bin=cctally\n'
        'exec "$_cct_bin" statusline "$@"\n',
    )
    assert app._is_cctally_statusline_command(f"bash {path}") is True


def test_recognizer_wrapper_self_contained_literal(app, monkeypatch, tmp_path):
    # bin/cctally-statusline itself dispatches to `cctally statusline`, so a
    # self-contained `cctally-statusline` token needs no following subcommand
    # (Codex R3 F1).
    path = _seed_legacy_script(app, monkeypatch, tmp_path,
                               '#!/bin/bash\nexec cctally-statusline "$@"\n')
    assert app._is_cctally_statusline_command(f"bash {path}") is True


def test_recognizer_wrapper_self_contained_indirection(app, monkeypatch, tmp_path):
    path = _seed_legacy_script(
        app, monkeypatch, tmp_path,
        '#!/bin/bash\n_cct_bin=cctally-statusline\nexec "$_cct_bin" "$@"\n',
    )
    assert app._is_cctally_statusline_command(f"bash {path}") is True


def test_recognizer_wrapper_comment_only_needle(app, monkeypatch, tmp_path):
    # The only cctally-statusline mention is inside a comment → NOT recognized.
    path = _seed_legacy_script(
        app, monkeypatch, tmp_path,
        '#!/bin/bash\n# used to be: exec cctally statusline "$@"\n'
        'exec ccusage statusline "$@"\n',
    )
    assert app._is_cctally_statusline_command(f"bash {path}") is False


def test_recognizer_wrapper_mixed_foreign_not_correlated(app, monkeypatch, tmp_path):
    # cctally appears (forecast --status-line) AND statusline appears (ccusage),
    # but never CORRELATED — must NOT be recognized (Codex R2 F1).
    path = _seed_legacy_script(
        app, monkeypatch, tmp_path,
        '#!/bin/bash\ncctally forecast --status-line >/dev/null\n'
        'exec ccusage statusline "$@"\n',
    )
    assert app._is_cctally_statusline_command(f"bash {path}") is False


def test_recognizer_wrapper_non_legacy_path(app, monkeypatch, tmp_path):
    # A script that DOES invoke cctally statusline but is NOT at a known
    # legacy path → not recognized (the path anchor bounds the scan).
    _seed_legacy_script(app, monkeypatch, tmp_path,
                        '#!/bin/bash\nexec cctally statusline "$@"\n')
    other = tmp_path / "elsewhere" / "custom.sh"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text('#!/bin/bash\nexec cctally statusline "$@"\n', encoding="utf-8")
    assert app._is_cctally_statusline_command(f"bash {other}") is False


def test_recognizer_wrapper_missing_file(app, monkeypatch, tmp_path):
    # Legacy path is configured but the file does not exist → not recognized.
    path = tmp_path / ".claude" / "statusline-command.sh"
    monkeypatch.setitem(sys.modules["cctally"].__dict__,
                        "LEGACY_STATUSLINE_PATHS", (path,))
    assert app._is_cctally_statusline_command(f"bash {path}") is False


# ── five-state classifier ───────────────────────────────────────────────


def test_classify_unavailable_from_none_sentinel(app):
    # The SetupError sentinel must be preserved as None → `unavailable`,
    # NOT coerced to {} (which would falsely read as `absent`).
    assert app._classify_statusline_refresh(None) == ("unavailable", None)


@pytest.mark.parametrize("settings", [{}, {"otherKey": 42}, {"hooks": {}}])
def test_classify_absent(app, settings):
    assert app._classify_statusline_refresh(settings) == ("absent", None)


@pytest.mark.parametrize(
    "block",
    [
        "not-a-dict",
        123,
        {"type": "ansi"},                                   # not a command block
        {"type": "command", "command": "ccusage statusline"},
        {"type": "command", "command": "echo hi"},
        {"type": "command"},                                # no command key
    ],
)
def test_classify_foreign(app, block):
    assert app._classify_statusline_refresh({"statusLine": block}) == ("foreign", None)


def test_classify_missing(app):
    s = {"statusLine": {"type": "command", "command": "cctally statusline"}}
    assert app._classify_statusline_refresh(s) == ("missing", None)


@pytest.mark.parametrize("value", [30, 5, 0, "fast", True, [1, 2], {"k": "v"}])
def test_classify_present_echoes_value_verbatim(app, value):
    s = {"statusLine": {"type": "command", "command": "cctally statusline",
                        "refreshInterval": value}}
    assert app._classify_statusline_refresh(s) == ("present", value)


# ── merge: add-when-absent / never-mutate / never-remove ─────────────────


def test_merge_adds_when_missing(app):
    s = {"statusLine": {"type": "command", "command": "cctally statusline"}}
    assert app._settings_merge_statusline_refresh_interval(s) is True
    assert s["statusLine"]["refreshInterval"] == 30


@pytest.mark.parametrize("value", [30, 5, "fast", 0])
def test_merge_never_mutates_present(app, value):
    s = {"statusLine": {"type": "command", "command": "cctally statusline",
                        "refreshInterval": value}}
    assert app._settings_merge_statusline_refresh_interval(s) is False
    assert s["statusLine"]["refreshInterval"] == value


def test_merge_noop_when_absent(app):
    s = {"otherKey": 1}
    assert app._settings_merge_statusline_refresh_interval(s) is False
    assert "statusLine" not in s  # never CREATES a block


def test_merge_noop_when_foreign(app):
    s = {"statusLine": {"type": "command", "command": "ccusage statusline"}}
    assert app._settings_merge_statusline_refresh_interval(s) is False
    assert "refreshInterval" not in s["statusLine"]


def test_merge_idempotent_double_install(app):
    s = {"statusLine": {"type": "command", "command": "cctally statusline"}}
    assert app._settings_merge_statusline_refresh_interval(s) is True   # adds
    assert app._settings_merge_statusline_refresh_interval(s) is False  # now present
    assert s["statusLine"]["refreshInterval"] == 30


def test_uninstall_leaves_statusline_untouched(app):
    # _settings_merge_uninstall removes cctally hook entries but must NEVER
    # touch the statusLine block or its refreshInterval.
    s = {
        "statusLine": {"type": "command", "command": "cctally statusline",
                       "refreshInterval": 30},
        "hooks": {
            "Stop": [
                {"matcher": "", "hooks": [
                    {"type": "command", "command": "/abs/cctally hook-tick"}]}
            ]
        },
    }
    out, removed = app._settings_merge_uninstall(s)
    assert removed == 1
    assert out["statusLine"] == {"type": "command", "command": "cctally statusline",
                                 "refreshInterval": 30}


# ── #1145 S2 §6.13: `setup --antigravity` (§8 F18 setup) ─────────────────

import datetime as _dt
import json as _json
import os as _os
import subprocess as _subprocess
import threading as _threading
import time as _time
from pathlib import Path as _Path

_REPO = _Path(__file__).resolve().parents[1]
_BIN = _REPO / "bin"
_AGS_FOREIGN = {"type": "command", "command": "printf 'foreign-line\\n'", "padding": 1,
                "stack_with_default": False}
_AGS_LAUNCHER = r'''
import json, sys
lib, pauses = sys.argv[1:3]
sys.path.insert(0, lib)
import _lib_antigravity_statusline as receiver
receiver._PAUSES.update(json.loads(pauses))
receiver.main(sys.argv[3:])
'''


def _ags_payload(fraction: float = 0.8) -> bytes:
    now = _dt.datetime.now(_dt.timezone.utc)
    quota = {}
    for bucket, offset in (("gemini-5h", 3600), ("gemini-weekly", 3 * 86400),
                           ("3p-5h", 7200), ("3p-weekly", 4 * 86400)):
        quota[bucket] = {
            "remaining_fraction": fraction, "reset_in_seconds": offset,
            "reset_time": (now + _dt.timedelta(seconds=offset)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
    return _json.dumps({"email": "alpha@example.invalid", "plan_tier": "Pro",
                        "version": "1.20.3", "quota": quota}).encode("utf-8")


class _AgsWorld:
    """A scratch HOME with agy's CLI root and a redirected data directory.
    Workers the receiver wakes report into a test barrier directory so that
    ``close()`` can prove none survives."""

    def __init__(self, tmp_path, monkeypatch):
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, self.home)
        import _cctally_core
        import _lib_antigravity_paths as P
        import _lib_antigravity_setup as AS
        self.core, self.P, self.AS = _cctally_core, P, AS
        self.data = _Path(_cctally_core.APP_DIR)
        self.cli = self.home / ".gemini" / "antigravity-cli"
        self.cli.mkdir(parents=True)
        self.target = self.cli / "settings.json"
        self.barrier = tmp_path / "barrier"
        self.barrier.mkdir()
        monkeypatch.setenv("CCTALLY_TEST_AGQ_BARRIER", str(self.barrier))
        monkeypatch.delenv("ANTIGRAVITY_DATA_DIR", raising=False)
        monkeypatch.setattr(AS, "_CRASH_HOOK", None)
        self.launcher = tmp_path / "ags_launcher.py"
        self.launcher.write_text(_AGS_LAUNCHER, encoding="utf-8")

    def write(self, text: str) -> bytes:
        self.target.write_text(text, encoding="utf-8")
        return self.target.read_bytes()

    def install(self, data=None):
        return self.AS.antigravity_install(data or self.data, self.home, force_dev=False)

    def uninstall(self, data=None):
        return self.AS.antigravity_uninstall(data or self.data, self.home, force_dev=False)

    def status(self, data=None):
        return self.AS.antigravity_setup_status(data or self.data, self.home)

    def manifest(self, data=None) -> dict:
        return _json.loads(self.P.manifest_path(data or self.data).read_text())

    def statusline(self) -> dict:
        return _json.loads(self.target.read_text())["statusLine"]

    def crash_at(self, monkeypatch, step: "str | None") -> None:
        def hook(at):
            if at == step:
                raise RuntimeError("simulated crash at " + at)
        monkeypatch.setattr(self.AS, "_CRASH_HOOK", hook if step else None)

    def run_command(self, payload: bytes, *, pauses=None):
        """Execute the registered command as agy would (``sh -c``), or the
        receiver it names under the pause seam."""
        command = self.statusline()["command"]
        if pauses:
            import shlex
            argv = shlex.split(command)
            cmd = [argv[0], str(self.launcher), str(_BIN), _json.dumps(pauses)] + argv[2:]
        else:
            cmd = ["/bin/sh", "-c", command]
        proc = _subprocess.run(cmd, input=payload, capture_output=True, timeout=30,
                               env=dict(_os.environ))
        return proc

    def snapshot(self) -> dict:
        """Every path under HOME with its bytes and mtime (``ns``)."""
        out = {}
        for root, dirs, files in _os.walk(self.home):
            for name in dirs + files:
                p = _Path(root) / name
                st = p.lstat()
                out[str(p)] = (st.st_mtime_ns,
                               p.read_bytes() if p.is_file() and not p.is_symlink() else None)
        return out

    def plant(self, n: int) -> str:
        """A receipt the receiver would have published, without a worker."""
        import _lib_accounts as A
        import _lib_antigravity_quota as Q
        now = _dt.datetime.now(_dt.timezone.utc)
        frame = Q.normalize_frame(_ags_payload(0.9 - n / 100), now)
        receipt = Q.build_receipt(
            frame, registration_id=self.manifest()["registration_id"],
            profile_key=Q.profile_key(self.P.cli_root(self.home)),
            account_key=A.account_key("antigravity", frame.email), alert_gates="off",
            alert_rules=None, captured_at=now, nonce=_os.urandom(16).hex())
        self.P.ensure_state_dir(self.data)
        name = self.P.spool_name(receipt["captured_at"], receipt["receipt_id"])
        (self.P.state_dir(self.data) / "spool" / name).write_bytes(Q.canonical_bytes(receipt))
        return receipt["receipt_id"]

    def frames(self) -> "set[str]":
        import sqlite3
        db = _Path(self.core.DB_PATH)
        if not db.exists():
            return set()
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            return {r[0] for r in conn.execute(
                "SELECT receipt_id FROM antigravity_quota_frames")}
        except sqlite3.OperationalError:
            return set()
        finally:
            conn.close()

    def spool_empty(self) -> bool:
        base = self.P.state_dir(self.data)
        return not list((base / "spool").glob("*.json")) and \
            not list((base / "spool" / "appended").glob("*.json"))

    def close(self) -> list:
        """Wait for the workers the receiver woke; kill and report survivors."""
        import signal
        path = self.barrier / "events.jsonl"
        pids = set()
        if path.exists():
            pids = {_json.loads(line)["pid"] for line in path.read_text().splitlines()
                    if line.strip() and _json.loads(line)["kind"] == "start"}
        survivors = []
        for pid in pids:
            deadline = _time.monotonic() + 60
            while _time.monotonic() < deadline:
                try:
                    _os.kill(pid, 0)
                except ProcessLookupError:
                    break
                _time.sleep(0.05)
            else:
                survivors.append(pid)
                _os.kill(pid, signal.SIGKILL)
        for proc in list(self.P._SPAWNED):
            proc.poll()
        return survivors


def _ags_case_sole_member_in_empty_object(w, monkeypatch):
    """Detects an inverse that leaves a dangling separator or whitespace when
    the managed member is the sole member of what was ``{}``: byte inverse on
    an untouched file, separator-aware inverse after agy reformatted it."""
    pre = w.write("{}")
    assert w.install().exit_code == 0
    assert w.status().status == "installed"
    value = w.manifest()["splice"]["value"]
    assert w.uninstall().exit_code == 0
    assert w.target.read_bytes() == pre
    # agy rewrote the file in its own layout: the separator-aware inverse.
    assert w.install().exit_code == 0
    value = w.manifest()["splice"]["value"]
    w.write('{\n    "statusLine": %s\n}\n' % value)
    restored = w.AS.inverse_splice(w.target.read_bytes(), w.manifest())
    assert restored == b"{}\n", restored
    assert w.uninstall().exit_code == 0
    assert _json.loads(w.target.read_text()) == {}
    assert w.status().status == "not_installed"


def _ags_case_inverse_with_keys_before_and_after(w, monkeypatch):
    """Detects an inverse that loses an unrelated edit made on either side
    of the managed member, or that does not restore a foreign command it
    chained; and a stored command that does not run the foreign one."""
    pre = w.write('{\n  "theme": "dark",\n  "statusLine": %s,\n  "vim": true\n}\n'
                  % _json.dumps(_AGS_FOREIGN))
    result = w.install()
    assert result.exit_code == 0 and result.status == "installed_chaining", result
    line = w.statusline()
    assert line["padding"] == 1 and line["stack_with_default"] is False
    assert "--chain" in line["command"]
    proc = w.run_command(_ags_payload())
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"foreign-line\n", b""), proc
    deadline = _time.monotonic() + 60
    while len(w.frames()) != 1:     # the stored command recorded the payload too
        assert _time.monotonic() < deadline, "the chained capture was never folded"
        _time.sleep(0.05)
    # Unrelated edits before and after the member survive the inverse.
    text = w.target.read_text().replace('"theme": "dark"', '"theme": "light",\n  "a": 1')
    text = text.replace('"vim": true', '"vim": false,\n  "z": [1, 2]')
    w.write(text)
    assert w.uninstall().exit_code == 0
    assert _json.loads(w.target.read_text()) == {
        "theme": "light", "a": 1, "statusLine": _AGS_FOREIGN, "vim": False, "z": [1, 2]}
    # An absent member is inserted after the last one and removed with its comma.
    pre = w.write('{\n  "theme": "dark",\n  "vim": true\n}\n')
    assert w.install().exit_code == 0
    assert w.statusline()["stack_with_default"] is True
    assert w.uninstall().exit_code == 0 and w.target.read_bytes() == pre
    assert w.install().exit_code == 0
    text = w.target.read_text().replace('"theme": "dark"', '"first": 0,\n  "theme": "dark"')
    w.write(text.rstrip("\n").rstrip("}") + ',\n  "last": 9\n}\n')
    assert w.uninstall().exit_code == 0
    assert _json.loads(w.target.read_text()) == {
        "first": 0, "theme": "dark", "vim": True, "last": 9}


_AGS_TRUSTED = "/scratch/agy-workspace"


def _agy_value(value_text: str, *, mutate=None) -> str:
    """The managed value as agy 1.5.25 re-serializes it (amendment A2): keys
    reordered, pretty-printed with 4-space inner indentation one level down,
    and apostrophes escaped as ``\\u0027`` so that only the decoded strings
    still match. ``mutate`` edits the parsed value first (real drift)."""
    value = _json.loads(value_text)
    value = dict(reversed(list(value.items())))
    if mutate is not None:
        mutate(value)
    text = _json.dumps(value, indent=4).replace("\n", "\n    ")
    return text.replace("'", "\\u0027")


def _agy_doc(members) -> bytes:
    """A whole settings document as agy writes it: 4-space indentation, one
    member per line, in the order given."""
    body = ",\n".join('    "%s": %s' % (key, text) for key, text in members)
    return ("{\n%s\n}\n" % body).encode("utf-8")


def _ags_case_agy_rewrite_keeps_ownership(w, monkeypatch):
    """Detects (amendment A2) an ownership check that compares the managed
    value's text, so that agy re-serializing the whole file (the trust
    prompt appends a ``trustedWorkspaces`` entry and pretty-prints the
    installed value with its keys reordered) reports drift, refuses the
    reinstall no-op or refuses uninstall forever; and an uninstall that then
    loses agy's trust edit or leaves the member's separator behind. Present
    member (a chained foreign command) and absent member alike."""
    trusted = _json.dumps([_AGS_TRUSTED])
    foreign_text = _json.dumps(_AGS_FOREIGN)
    # (pre-image, the member agy writes after the rewrite, expected restore)
    cases = (
        ('{\n  "theme": "dark",\n  "statusLine": %s,\n  "vim": true\n}\n' % foreign_text,
         "installed_chaining",
         lambda value: [("statusLine", value), ("theme", '"dark"'),
                        ("trustedWorkspaces", trusted), ("vim", "true")],
         [("statusLine", foreign_text), ("theme", '"dark"'),
          ("trustedWorkspaces", trusted), ("vim", "true")]),
        ('{\n  "theme": "dark",\n  "vim": true\n}\n', "installed",
         lambda value: [("statusLine", value), ("theme", '"dark"'),
                        ("trustedWorkspaces", trusted), ("vim", "true")],
         [("theme", '"dark"'), ("trustedWorkspaces", trusted), ("vim", "true")]),
        ('{\n  "theme": "dark",\n  "vim": true\n}\n', "installed",
         lambda value: [("theme", '"dark"'), ("vim", "true"), ("statusLine", value),
                        ("trustedWorkspaces", trusted)],
         [("theme", '"dark"'), ("vim", "true"), ("trustedWorkspaces", trusted)]),
    )
    for pre, want, rewritten, restored in cases:
        w.write(pre)
        result = w.install()
        assert (result.exit_code, result.status) == (0, want), result
        value = w.manifest()["splice"]["value"]
        agy = _agy_doc(rewritten(_agy_value(value)))
        assert agy != w.target.read_bytes() and _agy_value(value) != value
        w.target.write_bytes(agy)
        st = w.status()
        assert (st.status, st.reason) == (want, None), st
        assert w.AS.antigravity_setup_plan(w.data, w.home).action == "none"
        manifest_bytes = w.P.manifest_path(w.data).read_bytes()
        again = w.install()
        assert (again.exit_code, again.status, again.action) == (0, want, "none"), again
        assert again.detail["registration_id"] == w.manifest()["registration_id"]
        assert w.P.manifest_path(w.data).read_bytes() == manifest_bytes
        assert w.target.read_bytes() == agy
        result = w.uninstall()
        assert (result.exit_code, result.status) == (0, "not_installed"), result
        assert w.manifest()["state"] == "removed"
        assert w.target.read_bytes() == _agy_doc(restored), w.target.read_text()
        assert _json.loads(w.target.read_text())["trustedWorkspaces"] == [_AGS_TRUSTED]
        assert w.status().status == "not_installed"


def _ags_case_agy_rewrite_drain_resume_and_real_drift(w, monkeypatch):
    """Detects (amendment A2) a matcher loose enough to accept a changed
    registration — a changed command, an added field, ``true`` turned into
    ``1`` (bare ``==`` accepts it) or a duplicated key inside the value —
    and an uninstall interrupted after closing publication that cannot
    resume, fold its queued receipt and then remove the reformatted
    registration."""
    w.write('{\n  "theme": "dark"\n}\n')
    assert w.install().exit_code == 0
    value = w.manifest()["splice"]["value"]
    trusted = _json.dumps([_AGS_TRUSTED])

    def doc(text):
        return _agy_doc([("statusLine", text), ("theme", '"dark"'),
                         ("trustedWorkspaces", trusted)])

    dup = _agy_value(value).replace('"type": "command"',
                                    '"type": "command",\n        "type": "command"', 1)
    assert dup.count('"type"') == 2
    drifts = {
        "changed command": _agy_value(value, mutate=lambda v: v.update(
            command=v["command"] + " --extra")),
        "added field": _agy_value(value, mutate=lambda v: v.update(padding=0)),
        "true -> 1": _agy_value(value, mutate=lambda v: v.update(stack_with_default=1)),
        "duplicate key": dup,
    }
    for label, text in drifts.items():
        w.target.write_bytes(doc(text))
        assert w.status().status == "drifted", label
    for label, text in drifts.items():
        drifted = doc(text)
        w.target.write_bytes(drifted)
        result = w.uninstall()
        assert (result.exit_code, result.status) == (2, "drifted"), (label, result)
        assert w.target.read_bytes() == drifted, label
    # The refusals left the manifest draining: the reformatted registration
    # resumes the drain (folding a receipt queued in the meantime) first.
    assert w.manifest()["state"] == "draining"
    rid = w.plant(1)
    w.target.write_bytes(doc(_agy_value(value)))
    st = w.status()
    assert (st.status, st.inferred) == ("pending", "resume_drain")
    result = w.uninstall()
    assert (result.exit_code, result.status) == (0, "not_installed"), result
    assert rid in w.frames() and w.spool_empty()
    assert w.target.read_bytes() == _agy_doc([("theme", '"dark"'),
                                              ("trustedWorkspaces", trusted)])
    # A fresh install, crashed after closing publication, then rewritten.
    w.write('{\n  "theme": "dark"\n}\n')
    assert w.install().exit_code == 0
    value = w.manifest()["splice"]["value"]
    w.target.write_bytes(doc(_agy_value(value)))
    rid = w.plant(2)
    w.crash_at(monkeypatch, "uninstall:after_draining")
    with pytest.raises(RuntimeError):
        w.uninstall()
    w.crash_at(monkeypatch, None)
    assert w.manifest()["state"] == "draining" and not w.spool_empty()
    assert w.uninstall().exit_code == 0
    assert rid in w.frames() and w.spool_empty()
    assert w.target.read_bytes() == _agy_doc([("theme", '"dark"'),
                                              ("trustedWorkspaces", trusted)])


def _ags_case_receiver_paused_before_rename_while_uninstall_closes(w, monkeypatch):
    """Detects an uninstall that closes publication while a receiver that
    already passed its manifest check is still renaming: that receipt must be
    published, drained and folded before the settings are restored."""
    pre = w.write('{"theme": "dark"}\n')
    assert w.install().exit_code == 0
    box = {}
    receiver = _threading.Thread(
        target=lambda: box.setdefault("proc", w.run_command(
            _ags_payload(), pauses={"after_check": 0.7})), daemon=True)
    receiver.start()
    publish = w.P.state_dir(w.data) / "publish.lock"
    deadline = _time.monotonic() + 10
    while not (publish.exists() and w.P.lock_held(publish)):
        assert _time.monotonic() < deadline, "the receiver never took publish.lock"
        _time.sleep(0.005)
    result = w.uninstall()
    receiver.join(30)
    assert box["proc"].returncode == 0
    assert result.exit_code == 0, result
    assert len(w.frames()) == 1, "the paused receiver's receipt was drained and folded"
    assert w.spool_empty()
    assert w.target.read_bytes() == pre
    assert w.manifest()["state"] == "removed"


def _ags_case_crash_after_draining_resumes_drain(w, monkeypatch):
    """Detects a crashed uninstall that strands its receipts or restores the
    settings before the drain: the rerun resumes the drain first."""
    pre = w.write('{"theme": "dark"}\n')
    assert w.install().exit_code == 0
    rid = w.plant(1)
    w.crash_at(monkeypatch, "uninstall:after_draining")
    with pytest.raises(RuntimeError):
        w.uninstall()
    assert w.manifest()["state"] == "draining"
    assert w.target.read_bytes() != pre and not w.spool_empty()
    before = w.snapshot()
    st = w.status()
    assert (st.status, st.inferred) == ("pending", "resume_drain")
    assert w.snapshot() == before, "status wrote"
    w.crash_at(monkeypatch, None)
    assert w.uninstall().exit_code == 0
    assert rid in w.frames() and w.spool_empty()
    assert w.target.read_bytes() == pre


def _ags_case_two_data_directories(w, monkeypatch):
    """Detects a second data directory that chains or replaces another data
    directory's registration instead of refusing (one owner per target)."""
    w.write('{"theme": "dark"}\n')
    assert w.install().exit_code == 0
    installed = w.target.read_bytes()
    other = w.home / "other-data"
    other.mkdir(mode=0o700)
    assert w.status(other).status == "managed_elsewhere"
    for result in (w.install(other), w.uninstall(other)):
        assert (result.exit_code, result.status) == (2, "managed_elsewhere"), result
        assert result.lines == [w.AS.FOREIGN_MESSAGE]
    assert w.target.read_bytes() == installed
    assert not w.P.manifest_path(other).exists()
    assert w.uninstall().exit_code == 0


def _ags_case_created_file_recovery(w, monkeypatch):
    """Detects a crash that leaves a created settings file, or a pending
    manifest, that a rerun cannot finish or abort by its hashes; and read-only
    modes that write while classifying a pending manifest."""
    assert not w.target.exists()
    w.crash_at(monkeypatch, "install:after_pending")
    with pytest.raises(RuntimeError):
        w.install()
    assert not w.target.exists() and w.manifest()["state"] == "pending-install"
    assert (w.status().status, w.status().inferred) == ("pending", "abort")
    w.crash_at(monkeypatch, "install:after_replace")
    with pytest.raises(RuntimeError):
        w.install()          # resolves the abort, then crashes after its own replace
    assert w.target.exists() and w.manifest()["created_file"] is True
    assert (w.status().status, w.status().inferred) == ("pending", "finish")
    before = w.snapshot()
    env = dict(_os.environ)
    for mode in ("--status", "--dry-run"):
        proc = _subprocess.run([str(_BIN / "cctally"), "setup", "--antigravity", mode,
                                "--json"], capture_output=True, timeout=60, env=env)
        assert proc.returncode == 0, proc
        assert _json.loads(proc.stdout)["antigravity"]["status"] == "pending"
    assert w.snapshot() == before, "a read-only mode wrote"
    w.crash_at(monkeypatch, None)
    assert w.install().exit_code == 0 and w.manifest()["state"] == "committed"
    w.crash_at(monkeypatch, "uninstall:after_replace")
    with pytest.raises(RuntimeError):
        w.uninstall()
    assert not w.target.exists() and w.manifest()["state"] == "pending-uninstall"
    w.crash_at(monkeypatch, None)
    assert w.uninstall().exit_code == 0
    assert not w.target.exists() and w.manifest()["state"] == "removed"


def _ags_case_pristine_home_with_legacy_dir_previews(w, monkeypatch, tmp_path=None):
    """Detects a read-only preview that runs the legacy data-directory
    rename, creates a data directory or writes anywhere under a pristine
    HOME (status and dry run dispatch before the migration)."""
    home = w.home.parent / "pristine"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (home / ".gemini" / "antigravity-cli" / "settings.json").write_text('{"a": 1}\n')
    legacy = home / ".local" / "share" / "ccusage-subscription"
    legacy.mkdir(parents=True)
    (legacy / "marker").write_text("legacy")
    env = {k: v for k, v in _os.environ.items()
           if k not in ("CCTALLY_DATA_DIR", "CCTALLY_TEST_AGQ_BARRIER")}
    env.update(HOME=str(home), CCTALLY_DISABLE_DEV_AUTODETECT="1")

    def tree():
        return sorted((str(p), p.stat().st_mtime_ns) for p in home.rglob("*"))

    before = tree()
    for mode in ("--status", "--dry-run"):
        proc = _subprocess.run([str(_BIN / "cctally"), "setup", "--antigravity", mode],
                               capture_output=True, timeout=60, env=env)
        assert proc.returncode == 0, proc
        assert b"migrated data dir" not in proc.stderr
    assert tree() == before
    assert legacy.exists() and not (home / ".local" / "share" / "cctally").exists()


def _ags_case_refusals_and_hint(w, monkeypatch):
    """Detects a Claude/Codex-only flag accepted with ``--antigravity``, a
    mutating mode run from a dev checkout, or a plain-setup hint shown while
    agy's status line is already managed (or agy is absent)."""
    import argparse
    import _cctally_setup
    w.write('{"theme": "dark"}\n')
    base = dict(antigravity=True, status=False, dry_run=False, uninstall=False,
                purge=False, yes=False, json=False, force_dev=False,
                migrate_legacy_hooks=False, no_migrate_legacy_hooks=False)
    for flag in ("purge", "migrate_legacy_hooks", "no_migrate_legacy_hooks"):
        args = argparse.Namespace(**dict(base, **{flag: True}))
        assert _cctally_setup.cmd_setup(args) == 2
    monkeypatch.setattr(w.core, "_is_dev_checkout", lambda: True)
    assert _cctally_setup.cmd_setup(argparse.Namespace(**base)) == 2
    assert not w.P.manifest_path(w.data).exists()
    monkeypatch.setattr(w.core, "_is_dev_checkout", lambda: False)
    assert w.AS.plain_setup_hint(w.data, w.home) == w.AS.HINT_LINE
    assert _cctally_setup.cmd_setup(argparse.Namespace(**base)) == 0
    assert w.AS.plain_setup_hint(w.data, w.home) is None
    assert w.uninstall().exit_code == 0
    import shutil
    shutil.rmtree(w.home / ".gemini")
    assert w.AS.plain_setup_hint(w.data, w.home) is None
    assert w.status().status == "unavailable"


def _ags_setup_json(w, monkeypatch, **flags) -> "tuple[int, dict]":
    """``cctally setup --antigravity … --json`` in process: its exit code
    and its parsed envelope."""
    import argparse
    import contextlib
    import io
    import _cctally_setup
    monkeypatch.setattr(w.core, "_is_dev_checkout", lambda: False)
    args = dict(antigravity=True, status=False, dry_run=False, uninstall=False,
                purge=False, yes=False, json=True, force_dev=False,
                migrate_legacy_hooks=False, no_migrate_legacy_hooks=False)
    args.update(flags)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = _cctally_setup.cmd_setup(argparse.Namespace(**args))
    return code, _json.loads(out.getvalue())


def _ags_case_receiver_missing_reinstall_refuses(w, monkeypatch):
    """Detects a reinstall (or its dry run) that reports success while the
    registered receiver no longer exists, so agy keeps running a command that
    records nothing; and a recovery that the refusal's own advice cannot
    complete."""
    w.write('{"theme": "dark"}\n')
    assert w.install().exit_code == 0
    manifest = w.manifest()
    manifest["lib_dir"] = str(w.home / "uninstalled-cctally" / "lib")
    w.P.manifest_path(w.data).write_text(_json.dumps(manifest))
    assert w.status().status == "receiver_missing"
    before = w.snapshot()
    manifest_bytes = w.P.manifest_path(w.data).read_bytes()
    result = w.install()
    assert (result.exit_code, result.status) == (2, "receiver_missing"), result
    assert result.detail["reason"] == "receiver_missing", result
    assert any("--uninstall" in line for line in result.lines), result.lines
    code, envelope = _ags_setup_json(w, monkeypatch, dry_run=True)
    assert code == 2 and envelope["exit_code"] == 2, envelope
    assert envelope["antigravity"]["action"] == "refuse", envelope
    assert (envelope["antigravity"]["status"],
            envelope["antigravity"]["plan_reason"]) == ("receiver_missing",
                                                        "receiver_missing"), envelope
    assert w.snapshot() == before, "a refused reinstall wrote under HOME"
    assert w.P.manifest_path(w.data).read_bytes() == manifest_bytes
    # The advice works: uninstall, then install again.
    assert w.uninstall().exit_code == 0
    assert w.install().exit_code == 0
    assert w.status().status == "installed"
    assert w.uninstall().exit_code == 0


def _ags_case_unreadable_settings_refuse_with_envelope(w, monkeypatch):
    """Detects a settings file that is not one JSON object, or is larger than
    1 MiB, escaping setup as an uncaught error (exit 1, ``Error: …``, no
    ``--json`` envelope) instead of a classified exit 2 refusal that leaves
    the file and the data directory alone."""
    oversized = '{"pad": "%s"}\n' % ("x" * (1 << 20))
    nested = "[" * 200000  # json.loads raises RecursionError, not ValueError
    for mode, text, reason in (("uninstall", "{not json", "invalid_settings"),
                               ("uninstall", nested, "invalid_settings"),
                               ("uninstall", oversized, "settings_too_large"),
                               ("install", oversized, "settings_too_large")):
        pre = w.write(text)
        code, envelope = _ags_setup_json(w, monkeypatch, uninstall=mode == "uninstall")
        assert code == 2 and envelope["exit_code"] == 2, (mode, reason, envelope)
        body = envelope["antigravity"]
        assert (body["action"], body["reason"]) == ("refused", reason), (mode, body)
        assert body["status"] in w.AS.STATUS_VALUES, body
        assert w.target.read_bytes() == pre, (mode, reason)
        assert not w.P.manifest_path(w.data).exists(), (mode, reason)
    # Plain ``cctally setup`` only hints; a pathological agy file must not
    # crash it.
    w.write(nested)
    assert w.AS.plain_setup_hint(w.data, w.home) is None


_AGS_CASES = {
    name[len("_ags_case_"):]: fn for name, fn in sorted(globals().items())
    if name.startswith("_ags_case_")
}


@pytest.mark.parametrize("case", sorted(_AGS_CASES))
def test_antigravity_setup_restores_foreign_statusline(case, tmp_path, monkeypatch):
    """#1145 S2 §8 F18 setup (§6.13): the registration in agy's
    ``settings.json`` installs, chains, refuses and recovers, and uninstall
    restores the pre-image — byte for byte when nothing else changed, else
    keeping every unrelated edit. Every receipt published under the
    registration is folded before it is removed. No worker survives a case."""
    w = _AgsWorld(tmp_path, monkeypatch)
    try:
        _AGS_CASES[case](w, monkeypatch)
    finally:
        survivors = w.close()
    assert survivors == [], survivors
