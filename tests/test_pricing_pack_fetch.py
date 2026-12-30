"""Fetching, choosing and using a pricing pack (#1185, spec §4.3-§4.5).

Each test names the failure a user would meet: a cost from the wrong prices, a
request that says too much, or an installation that updates although it was
told not to.

The in-process tests judge packs and never install one. A test that prices from
a pack runs a copy of the program without a `.git` folder, as npm installs it.
"""
import datetime as dt
import fcntl
import http.server
import json
import os
import pathlib
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

import _lib_test_isolation
from conftest import load_script, redirect_paths

ROOT = pathlib.Path(__file__).resolve().parent.parent
NEW_MODEL = "claude-new-9"
CARD = {"input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07}


def _day(text, days):
    return (dt.date.fromisoformat(text) + dt.timedelta(days=days)).isoformat()


def _document(lib, *, days=1, ag_days=0, change=None):
    """This version's prices as published ``days`` later, with a new model."""
    doc = json.loads(lib.encode(lib.embedded_pack()))
    for key, moved in (("claudeCodex", days), ("antigravity", ag_days)):
        doc["revision"][key] = _day(doc["revision"][key], moved)
    if days:
        doc["claudeCodex"]["claudeModels"][NEW_MODEL] = dict(CARD)
    if change:
        change(doc)
    return json.dumps(doc)


def _stored(lib, text, **changes):
    import hashlib
    return json.dumps({"format": lib.FORMAT, "payload": text, "sha256":
                       hashlib.sha256(text.encode()).hexdigest(), **changes})


@pytest.fixture
def app(monkeypatch, tmp_path):
    """`_cctally_pricing_pack` as an installed cctally runs it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = sys.modules["_cctally_core"]
    pp = ns["_cctally_pricing_pack"]
    monkeypatch.setattr(core, "_has_git_checkout_marker", lambda: False)
    monkeypatch.delenv(pp.DISABLE_ENV)
    # Publications of the next days are due whatever this version's dates are.
    built_in = pp._pack_lib().embedded_pack().revision
    built_in = max(built_in.claude_codex, built_in.antigravity)
    monkeypatch.setattr(pp, "_today",
                        lambda: dt.date.fromisoformat(_day(built_in, 5)))
    core.APP_DIR.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        ns=ns, core=core, pp=pp, lib=pp._pack_lib(),
        store=lambda text, **kw: core.PRICING_PACK_PATH.write_text(
            _stored(pp._pack_lib(), text, **kw)),
        state=lambda: json.loads(core.PRICING_UPDATE_STATE_PATH.read_text()),
        # The next attempt is allowed again.
        wait=lambda: core.PRICING_UPDATE_LAST_FETCH_PATH.unlink(missing_ok=True),
        config=lambda value: core.CONFIG_PATH.write_text(
            json.dumps({"pricing": {"auto_update": value}})))


@pytest.fixture
def host(monkeypatch):
    """A loopback pack server that records what it is asked."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            host.requests.append((self.command, self.path, dict(self.headers.items())))
            if host.etag and self.headers.get("If-None-Match") == host.etag:
                self.send_response(304)
                self.end_headers()
                return
            self.send_response(host.status)
            for name, value in host.headers.items():
                self.send_header(name, value)
            if host.etag:
                self.send_header("ETag", host.etag)
            if "Content-Length" not in host.headers:
                self.send_header("Content-Length", str(len(host.body)))
            self.end_headers()
            self.wfile.write(host.body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host = SimpleNamespace(requests=[], status=200, headers={}, etag=None, body=b"")
    host.url = f"http://127.0.0.1:{server.server_port}/v1/pack.json"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("CCTALLY_TEST_PRICING_PACK_URL", host.url)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    yield host
    server.shutdown()
    server.server_close()


# ── The worker ────────────────────────────────────────────────────────────

def test_a_fetch_stores_the_pack_and_says_nothing_about_the_user(app, host):
    """Fails when a new model stays at $0 after a fetch, or when the request
    tells the host who asks, which version runs or what was used."""
    host.body, host.etag = _document(app.lib).encode(), '"one"'
    assert app.pp.do_pricing_update() == "updated"
    (method, path, headers), = host.requests
    assert (method, path) == ("GET", "/v1/pack.json")
    assert {name.lower() for name in headers} == {
        "host", "user-agent", "accept-encoding", "connection"}
    assert headers["User-Agent"] == "cctally-pricing-update"
    selection = app.pp.select()
    assert selection.kind == "pack" and NEW_MODEL in selection.pack.claude
    state = app.state()
    assert state["schemaVersion"] == 1 and state["outcome"] == "updated"
    assert state["lastSuccessAt"] == state["lastAttemptAt"]
    assert state["revisionSeen"] == {
        "claudeCodex": selection.pack.revision.claude_codex,
        "antigravity": selection.pack.revision.antigravity}

    assert app.pp.do_pricing_update() == "skipped"    # within 6 hours
    assert len(host.requests) == 1
    app.wait()
    assert app.pp.do_pricing_update() == "current"
    assert host.requests[1][2]["If-None-Match"] == '"one"'
    assert app.pp.select().kind == "pack"


def _redirect(app, host):
    host.status, host.headers = 302, {"Location": host.url + "?moved"}


def _oversize(app, host):
    host.body = b" " * (app.lib.MAX_BYTES + 1)


def _cut_off(app, host):
    host.headers = {"Content-Length": str(len(host.body) + 10)}


def _missing(app, host):
    host.status = 404


def _needs_upgrade(app, host):
    host.body = _document(app.lib, days=3, change=lambda d: d.update(
        minCctallyVersion="999.0.0")).encode()


def _same_date_other_price(app, host):
    host.body = _document(app.lib, days=2, change=lambda d: d["claudeCodex"][
        "claudeModels"].update({NEW_MODEL: {**CARD, "input_cost_per_token": 5e-06}})
    ).encode()


def _huge_number(app, host):
    host.body = host.body.replace(b"1.5e-05", b"1" * 400, 1)


def _unprintable_key(app, host):
    host.body = _document(app.lib, days=3, change=lambda d: d.update(
        {"\ud800\x1b[2J": 1})).encode()


def _not_this_computer(app, host):
    os.environ["CCTALLY_TEST_PRICING_PACK_URL"] = "http://192.0.2.1/v1/pack.json"


@pytest.mark.parametrize("break_it, outcome", [
    (_redirect, "failed"), (_missing, "failed"), (_cut_off, "failed"),
    (_not_this_computer, "failed"), (_oversize, "rejected"),
    (_same_date_other_price, "rejected"), (_huge_number, "rejected"),
    (_unprintable_key, "rejected"), (_needs_upgrade, "needs_upgrade")])
def test_a_bad_answer_leaves_the_last_good_pack(app, host, break_it, outcome):
    """Fails when one bad publication or a broken network takes away a price
    that already worked."""
    app.store(_document(app.lib, days=2))
    before = app.core.PRICING_PACK_PATH.read_bytes()
    host.body = _document(app.lib, days=3).encode()
    break_it(app, host)
    assert app.pp.do_pricing_update() == outcome
    assert len(host.requests) == (0 if break_it is _not_this_computer else 1)
    assert app.core.PRICING_PACK_PATH.read_bytes() == before
    assert app.pp.select().kind == "pack"
    state = app.state()
    assert state["outcome"] == outcome and state["detail"].isprintable()
    assert state["detail"]
    assert state["lastSuccessAt"] is None


@pytest.mark.parametrize("stored, published, outcome, kept", [
    (None, 0, "current", None),
    (None, -3, "current", None),
    (3, 2, "current", 3),
    (3, 3, "current", 3),
    (3, 4, "updated", 4),
    (-3, 1, "updated", 1),
], ids=["same as built in", "older than built in", "older than stored",
        "same as stored", "newer than stored", "over an outdated copy"])
def test_only_a_newer_revision_replaces_what_is_there(
        app, host, stored, published, outcome, kept):
    """Fails when an older publication lowers a user back to old prices."""
    if stored is not None:
        app.store(_document(app.lib, days=stored))
    host.body, host.etag = _document(app.lib, days=published).encode(), '"one"'
    assert app.pp.do_pricing_update() == outcome
    # The tag of the stored copy, and of no other, spares the next download.
    assert app.state()["etag"] == ('"one"' if published == kept else None)
    if kept is None:
        assert not app.core.PRICING_PACK_PATH.exists()
        assert app.pp.select().kind == "embedded"
    else:
        assert app.pp.select().pack.claude_codex_date == _day(
            app.lib.embedded_pack().claude_codex_date, kept)


@pytest.mark.parametrize("damage", ["truncated", "digest", "not JSON"])
def test_a_damaged_copy_is_not_used_and_is_fetched_again(app, host, damage):
    """Fails when a half-written file prices a report, or when the entity tag
    of the lost copy keeps the server from sending a new one."""
    host.body, host.etag = _document(app.lib).encode(), '"one"'
    app.pp.do_pricing_update()
    good = app.core.PRICING_PACK_PATH.read_text()
    app.core.PRICING_PACK_PATH.write_text({
        "truncated": good[:len(good) // 2], "not JSON": "oops",
        "digest": good.replace("3e-06", "4e-06", 1)}[damage])
    assert app.pp.select().kind == "damaged"
    assert app.pp.current_answer() == "unknown"
    app.wait()
    assert app.pp.do_pricing_update() == "updated"
    assert "If-None-Match" not in host.requests[1][2]
    assert app.pp.select().kind == "pack"


def test_a_second_worker_leaves_at_once(app, host):
    """Fails when two commands fetch at the same time."""
    with open(app.core.PRICING_UPDATE_LOCK_PATH, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert app.pp.do_pricing_update() == "skipped"
    assert host.requests == []
    assert not app.core.PRICING_UPDATE_STATE_PATH.exists()


def test_a_replaced_data_folder_gets_no_file(app, host, monkeypatch):
    """Fails when the worker writes into a folder that took the place of a
    disk that was unplugged (#1001)."""
    data_dir = sys.modules["_lib_data_dir"]

    def lost():
        raise data_dir.DataDirLost("gone")

    monkeypatch.setattr(data_dir, "require_admitted", lost)
    before = sorted(app.core.APP_DIR.iterdir())
    assert app.pp.cmd_pricing_update_internal(None) == 0
    assert host.requests == [] and sorted(app.core.APP_DIR.iterdir()) == before


# ── Off ───────────────────────────────────────────────────────────────────

def _turn_off(app, monkeypatch, how):
    if how == "env":
        monkeypatch.setenv(app.pp.DISABLE_ENV, "1")
    elif how == "config":
        app.config(False)
    else:
        monkeypatch.setattr(app.core, "_has_git_checkout_marker", lambda: True)


@pytest.mark.parametrize("how", ["env", "config", "checkout"])
def test_off_fetches_nothing_uses_nothing_and_keeps_the_copy(
        app, host, monkeypatch, how):
    """Fails when an installation updates although the user turned it off, or
    a development checkout prices from a download."""
    app.store(_document(app.lib))
    assert app.pp.select().kind == "pack" and app.pp.facts()
    before = {p.name: p.read_bytes() for p in app.core.APP_DIR.iterdir()}
    _turn_off(app, monkeypatch, how)
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: pytest.fail("started a worker"))
    assert app.pp.updates_state() == (False, how)
    assert app.pp.select().kind == "embedded"
    assert app.pp.facts() is None
    assert app.pp.spawn_if_due() is False
    assert app.pp.do_pricing_update() == "skipped"
    assert app.pp.current_answer() == "not-newer"
    assert host.requests == []
    after = {p.name: p.read_bytes() for p in app.core.APP_DIR.iterdir()}
    after.pop("config.json", None)
    before.pop("config.json", None)
    assert after == before


def test_without_a_stored_pack_nothing_else_is_read(app, monkeypatch):
    """The status line asks on every render: it must stay one `stat`."""
    monkeypatch.setattr(app.pp, "updates_state",
                        lambda *a: pytest.fail("read the configuration"))
    monkeypatch.setattr(app.pp, "_read_selection",
                        lambda: pytest.fail("opened the pack"))
    assert app.pp.select().kind == "embedded"


# ── Starting the worker ───────────────────────────────────────────────────

def test_a_command_starts_the_worker_every_six_hours(app, monkeypatch):
    """Fails when prices are never fetched, or a worker starts per command."""
    started = []
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: started.append(command) or True)
    monkeypatch.delenv("CCTALLY_DISABLE_UPDATE_CHECK")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    hook = app.ns["_post_command_update_hooks"]
    monkeypatch.setitem(app.ns, "_is_update_check_due", lambda config: False)
    for command in ("_pricing-update", "doctor", "pricing-check"):
        hook(command, SimpleNamespace())
    assert started == []
    stamp = app.core.PRICING_UPDATE_LAST_FETCH_PATH
    for age_hours, expected in ((None, 1), (5.9, 1), (6.1, 2), (-1, 3)):
        if age_hours is not None:
            stamp.touch()
            when = stamp.stat().st_mtime - age_hours * 3600
            os.utime(stamp, (when, when))
        hook("daily", SimpleNamespace())
        assert started == ["_pricing-update"] * expected, age_hours


# ── What a new process would use now ──────────────────────────────────────

def _newer_pack(app, tmp):
    app.store(_document(app.lib))


def _newer_antigravity(app, tmp):
    app.store(_document(app.lib, days=0, ag_days=1))


def _damaged(app, tmp):
    app.core.PRICING_PACK_PATH.write_text("oops")


def _other_version(app, tmp):
    app.store(_document(app.lib, change=lambda d: d.update(
        minCctallyVersion="999.0.0")))


def _older_pack(app, tmp):
    app.store(_document(app.lib, days=-1))


def _keg(tmp, name, date):
    folder = tmp / name / "libexec" / "bin"
    folder.mkdir(parents=True)
    (folder / "cctally").write_text("")
    source = (ROOT / "bin" / "_lib_pricing.py").read_text()
    if date is not None:
        source = "\n".join(
            f'PRICING_SNAPSHOT_DATE = "{date}"'
            if line.startswith("PRICING_SNAPSHOT_DATE = ") else line
            for line in source.split("\n"))
    (folder / "_lib_pricing.py").write_text(source)
    return folder / "cctally"


def _upgrade(days):
    """Homebrew: the command is a link that now names another keg."""
    def change(app, tmp):
        date = _day(app.lib.embedded_pack().claude_codex_date, days)
        (tmp / "cctally").unlink()
        (tmp / "cctally").symlink_to(_keg(tmp, "new", date))
    return change


def _overwritten(app, tmp):
    """npm: the files change in place."""
    path = tmp / "old" / "libexec" / "bin" / "_lib_pricing.py"
    date = _day(app.lib.embedded_pack().claude_codex_date, 1)
    path.unlink()
    path.write_text(f'PRICING_SNAPSHOT_DATE = "{date}"\n')


def _half_written(app, tmp):
    path = tmp / "old" / "libexec" / "bin" / "_lib_pricing.py"
    path.unlink()
    path.write_text("# nothing yet\n")


def _uninstalled(app, tmp):
    (tmp / "cctally").unlink()


@pytest.mark.parametrize("change, answer", [
    (lambda app, tmp: None, "not-newer"),
    (_newer_pack, "newer"),
    (_newer_antigravity, "newer"),
    (_older_pack, "not-newer"),
    (_damaged, "unknown"),
    (_other_version, "not-newer"),
    (_upgrade(1), "newer"),
    (_upgrade(0), "not-newer"),
    (_upgrade(-1), "not-newer"),
    (_overwritten, "newer"),
    (_half_written, "unknown"),
    (_uninstalled, "unknown"),
], ids=["nothing changed", "newer pack", "newer Antigravity prices",
        "older pack", "damaged pack", "pack for another version", "new keg",
        "new keg with the same prices", "downgrade", "upgrade in place",
        "half-written upgrade", "uninstalled"])
def test_a_running_process_knows_when_it_is_out_of_date(
        app, monkeypatch, tmp_path, change, answer):
    """Fails when an old dashboard overwrites a cost that a newer process
    wrote, or when a current one stops storing costs."""
    entry = _keg(tmp_path, "old", None)
    (tmp_path / "cctally").symlink_to(entry)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "cctally")])
    monkeypatch.setattr(app.pp._pricing(), "__file__",
                        str(entry.parent / "_lib_pricing.py"))
    app.pp.adopt()
    change(app, tmp_path)
    assert app.pp.current_answer() == answer
    assert app.pp.current_answer() == answer    # also from what it remembers


def test_a_process_on_the_newest_pack_is_up_to_date(app, monkeypatch):
    """Fails when a dashboard holds back its own costs for ever, also after
    the user turned updates off."""
    app.store(_document(app.lib))
    selection = app.pp.select()
    monkeypatch.setattr(app.pp, "_adopted", selection)
    assert app.pp.active() == (selection.pack.revision, "downloaded",
                               selection.payload)
    assert app.pp.current_answer() == "not-newer"
    app.config(False)
    assert app.pp.current_answer() == "not-newer"
    app.config(True)
    app.store(_document(app.lib, days=2))
    assert app.pp.current_answer() == "newer"


# ── A real installation ───────────────────────────────────────────────────

@pytest.fixture(scope="module")
def install(tmp_path_factory):
    """The shipped files without a `.git` folder."""
    root = tmp_path_factory.mktemp("install")
    files = json.loads((ROOT / "package.json").read_text())["files"]
    for name in [f for f in files if f.startswith("bin/")] + [
            "bin/cctally", "CHANGELOG.md", "package.json"]:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes((ROOT / name).read_bytes())
    return root


@pytest.fixture
def home(tmp_path):
    """A home folder with one request to a model this version does not know:
    1M input tokens, $3.00 at the pack's price."""
    project = tmp_path / ".claude" / "projects" / "-work"
    project.mkdir(parents=True)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    (project / "s1.jsonl").write_text(json.dumps({
        "type": "assistant", "timestamp": now, "sessionId": "s1", "cwd": "/work",
        "requestId": "r1", "message": {
            "id": "m1", "role": "assistant", "model": NEW_MODEL, "content": [],
            "usage": {"input_tokens": 1_000_000, "output_tokens": 0,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0}}}) + "\n")
    data = tmp_path / ".local" / "share" / "cctally"
    data.mkdir(parents=True)
    return SimpleNamespace(root=tmp_path, data=data)


def _run(root, home, *args, env=None, stdin="", code=None):
    environ = {k: v for k, v in os.environ.items()
               if k not in ("CCTALLY_DISABLE_PRICING_UPDATES", "CCTALLY_DATA_DIR")}
    environ.update(HOME=str(home.root), TZ="Etc/UTC", **(env or {}))
    command = [sys.executable] + (
        ["-c", code] if code else [str(root / "bin" / "cctally")]) + list(args)
    with _lib_test_isolation.retention_launch_control(
            "production-behavior", "an installed copy without a .git folder"):
        return subprocess.run(command, env=environ, input=stdin, text=True,
                              capture_output=True, timeout=60)


def _cost(run):
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)["totals"]["totalCost"]


DAILY = ("daily", "--json", "--mode", "calculate")


def test_every_way_to_start_cctally_prices_from_the_stored_pack(install, home):
    """Fails when a report, the status line or a hidden worker prices from the
    built-in tables while another one uses the pack: two costs for one day."""
    import _lib_pricing_pack as lib
    assert _cost(_run(install, home, *DAILY)) == 0
    (home.data / "pricing-pack-v1.json").write_text(_stored(lib, _document(lib)))
    assert _cost(_run(install, home, *DAILY)) == pytest.approx(3.0)

    line = _run(install, home, "statusline", "--cost-source", "cctally",
                stdin=json.dumps({
                    "session_id": "s1", "cost": {"total_cost_usd": 0.0},
                    "model": {"id": NEW_MODEL, "display_name": "New"}}))
    assert "$3.00" in line.stdout, line.stdout + line.stderr

    # A worker is dispatched before the parser. This one refuses its request,
    # after the point where the prices are chosen.
    worker = _run(install, home, code=(
        "import runpy, sys\n"
        f"sys.argv = [{str(install / 'bin' / 'cctally')!r}, '_bulk-pass']\n"
        "try:\n    runpy.run_path(sys.argv[0], run_name='__main__')\n"
        "except SystemExit:\n    pass\n"
        "import _lib_pricing\nprint(_lib_pricing.installed_revision()[0])\n"))
    assert worker.stdout.strip() == _day(
        lib.embedded_pack().claude_codex_date, 1), worker.stderr


@pytest.mark.parametrize("how", ["config", "checkout"])
def test_off_gives_the_output_of_a_version_without_packs(install, home, how):
    """Fails when turning updates off, or a checkout, still changes a cost or
    adds a line to a diagnosis."""
    import _lib_pricing_pack as lib
    root = ROOT if how == "checkout" else install
    env = {"CCTALLY_AS_OF": lib.embedded_pack().claude_codex_date + "T12:00:00Z"}
    if how == "config":
        (home.data / "config.json").write_text(
            json.dumps({"pricing": {"auto_update": False}}))

    def outputs():
        doctor = json.loads(_run(root, home, "doctor", "--json", env=env).stdout)
        return (_run(root, home, *DAILY, env=env).stdout,
                _run(root, home, "pricing-check", "--offline", "--json",
                     env=env).stdout,
                [(check["id"], check["severity"]) for category in
                 doctor["categories"] for check in category["checks"]])

    _run(root, home, *DAILY, env=env)    # fill the cache once
    before = outputs()
    pack = home.data / "pricing-pack-v1.json"
    pack.write_text(_stored(lib, _document(lib)))
    stored = pack.read_bytes()
    assert outputs() == before
    assert pack.read_bytes() == stored
    assert [p.name for p in home.data.glob("pricing-*")] == [pack.name]


def _worker_revision():
    import _lib_pricing
    return _lib_pricing.installed_revision()


def test_a_diagnosis_worker_prices_as_the_dashboard_does(app, monkeypatch):
    """Fails when the diagnosis view prices from other tables than the
    dashboard around it: the worker loads the program and never runs `main`."""
    import concurrent.futures
    import multiprocessing
    import _cctally_diagnosis_sources as sources
    app.store(_document(app.lib))
    monkeypatch.setattr(app.pp, "_adopted", app.pp.select())
    app.store(_document(app.lib, days=2))    # newer than what the parent uses
    with concurrent.futures.ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn"),
            initializer=sources._spawn_worker_init,
            initargs=sources._worker_initargs()) as pool:
        found = pool.submit(_worker_revision).result()
    assert found[0] == _day(app.lib.embedded_pack().claude_codex_date, 1)


_FIND_OLD_VALUES = """
import importlib, importlib.machinery, importlib.util, json, pathlib, sys, types
root = pathlib.Path(sys.argv[1])
sys.argv = [str(root / "bin" / "cctally")]
sys.path.insert(0, str(root / "bin"))
loader = importlib.machinery.SourceFileLoader("cctally", sys.argv[0])
main = importlib.util.module_from_spec(
    importlib.util.spec_from_loader("cctally", loader))
sys.modules["cctally"] = main
loader.exec_module(main)
for name in json.loads((root / "package.json").read_text())["files"]:
    if name.startswith("bin/_") and name.endswith(".py"):
        importlib.import_module(pathlib.Path(name).stem)
import _lib_pricing as p
plain = ["PRICING_SNAPSHOT_DATE", "ANTIGRAVITY_PRICING_SNAPSHOT_DATE",
         "ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF", "ANTIGRAVITY_EFFORT_SUFFIXES",
         "CODEX_FAST_MULTIPLIER_FALLBACK", "CACHE_WRITE_1H_MULTIPLIER"]
old = {name: getattr(p, name) for name in plain}
tables = {name: set(value if isinstance(value, dict) else map(str, value))
          for name, value in vars(p).items()
          if name.isupper() and isinstance(value, (dict, list)) and any(
              value is t for t in [*p._PRICING_TABLE_FIELDS.values(),
                                   *p._PRICING_LIST_FIELDS.values()])}
sys.modules["_cctally_pricing_pack"].adopt()
same = [name for name in plain if getattr(p, name) == old[name]]
def stale(value):
    # A number is compared by identity: 2.0 is also an ordinary constant.
    for name, before in old.items():
        if value is before or (not isinstance(before, float)
                               and type(value) is type(before) and value == before):
            return name
    if isinstance(value, (dict, list, tuple, set, frozenset)) and value:
        try:
            keys = set(value) if not isinstance(value, list) else set(map(str, value))
        except TypeError:
            return None
        return next((name for name, was in tables.items() if keys == was), None)
found = []
for module in list(sys.modules.values()):
    where = getattr(module, "__file__", None) or ""
    if not where.startswith(str(root / "bin")):
        continue
    for name, value in list(vars(module).items()):
        held = [(name, value)]
        if isinstance(value, types.FunctionType):
            held += [(name + "()", item) for item in (
                *(value.__defaults__ or ()), *(value.__kwdefaults__ or {}).values())]
        elif isinstance(value, type) and value.__module__ == module.__name__:
            held += [(name + "." + key, item) for key, item in vars(value).items()]
        found += [f"{module.__name__}.{key}: {stale(item)}"
                  for key, item in held if stale(item)]
print(json.dumps({"same": same, "found": sorted(set(found))}))
"""


def test_no_module_keeps_an_old_price_after_adoption(install, home):
    """Fails when a module copied a price or a list of models at import, so
    one report still uses the old value after an update."""
    import _lib_pricing_pack as lib

    def change(doc):
        cc, ag = doc["claudeCodex"], doc["antigravity"]
        cc["codexFastFallbackMultiplier"], cc["cacheWrite1hMultiplier"] = 2.25, 2.5
        for table, value in (("codexModels", {
                "input_cost_per_token": 1e-06, "output_cost_per_token": 1e-06,
                "cache_read_input_token_cost": 1e-06}), ("codexAliases", "gpt-5"),
                ("claudeFastMultipliers", 3.0), ("codexFastMultipliers", 3.0)):
            cc[table]["gpt-new"] = value
        ag["effortSuffixes"].append("-ultra")
        ag["verifiedRelationModels"].append("gemini-new")
        ag["models"]["gemini-new"] = ag["models"]["gemini-helium"]
        ag["ambiguity"]["gemini-new"] = ag["ambiguity"]["gemini-helium"]
        doc["driftAllowlist"].append({"model": "gpt-new", "reason": "test"})

    (home.data / "pricing-pack-v1.json").write_text(
        # Two days: one later could be this version's Claude date.
        _stored(lib, _document(lib, days=3, ag_days=20, change=change)))
    run = _run(install, home, str(install), code=_FIND_OLD_VALUES)
    assert run.returncode == 0, run.stderr[-3000:]
    assert json.loads(run.stdout) == {"same": [], "found": []}
