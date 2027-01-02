"""What the conversation reader answers for one fixed set of transcript files.

The corpus under `tests/fixtures/transcripts/corpus` holds provider files.
`layout.json` there says in which order they appear and who is signed in. The
answers under `tests/fixtures/transcripts/oracle` were written by the reader
that `oracle/meta.json` names. A later reader proves that nothing was lost by
giving the same answers for the same files. Never write that folder again: an
oracle that comes from the reader under test proves nothing.

Everything goes through surfaces a user has: the dashboard's HTTP routes and the
command line. Nothing here knows how a store is laid out, except `settle`.

    root = tmp_path
    environ.update(environment(root))        # before bin/cctally is loaded
    ns = load_script_module().__dict__
    answers = collect(ns, root)              # {surface: {request: answer}}
    problems = compare(read_oracle(), answers)

As a script with `--out FOLDER` it writes the answers of this tree there.
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import copy
import dataclasses
import datetime as dt
import io
import json
import os
import pathlib
import re
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import urllib.parse
from http.client import HTTPConnection

_TESTS = pathlib.Path(__file__).resolve().parent
_BIN = _TESTS.parent / "bin"
for _entry in (str(_BIN), str(_TESTS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import _transcript_seed as seed  # noqa: E402
from _support_http import PRESENCE_BACKSTOP_SECONDS, start, stop  # noqa: E402

FIXTURES = _TESTS / "fixtures" / "transcripts"
CORPUS = FIXTURES / "corpus"
ORACLE = FIXTURES / "oracle"
AS_OF = "2026-08-01T00:00:00Z"
#: Identities that hash a path see this root, whatever folder a run uses.
LOGICAL_ROOT = "/transcript-oracle"
#: A fixed file time, so that no surface can depend on when the corpus was
#: checked out.
_MTIME = int(dt.datetime(2026, 7, 31, tzinfo=dt.timezone.utc).timestamp())
_HOMES = {"claude": "home/.claude/projects", "codex-a": "codex-a",
          "codex-b": "codex-b"}

SURFACES = (
    "rail", "facets", "detail", "outline", "prompts", "find", "search",
    "export", "payload", "media", "explain",
)

#: The only differences `compare` accepts; `meta.json` repeats them.
#: `timestamp_keys` name the time of an entry that stands for one record.
#: `id_fields` are the places that hold an `anchor.id`: the values may differ,
#: but two places that agree in the oracle agree in the answer and the reverse.
#: `state_fields` may be added to any object; the oracle holds none of them.
#: `dated_fields` move with every update of the price list.
#: `widened_patterns` name the secret patterns of an anonymization plan that
#: find more than the recorded ones (#1276). Two patterns with that name now
#: stand in the place of the recorded one, and only their `source` may differ.
#: `cut_texts` are the Codex texts that the recorded reader cut at 16,000
#: characters without a word (#1272), each by its file and line in the corpus.
#: A message must now be whole. The export must mark the tool output as cut.
#: `claude_explain_keys` are the keys that `explain` adds to a Claude result
#: since #1279: how many sessions left no transcript, and its fingerprint.
ALLOWED = {
    "anchor_id": {"id_fields": ["anchor.id", "last_anchor.id",
                                "page.next_after", "page.prev_before"]},
    "equal_timestamps": {"timestamp_keys": ["ts", "timestamp_utc"],
                         "text_sections": "a heading that ends in a time"},
    "state_fields": ["source_state", "source_state_reason", "incomplete",
                     "indexing", "partial"],
    "widened_patterns": ["secret-assignment"],
    "dated_fields": ["pricingSnapshotDate"],
    "cut_texts": {
        "message": [
            "codex-a/sessions/2026/07/14/mirror-pairing.jsonl:6",
            "codex-a/sessions/2026/07/14/mirror-pairing.jsonl:7"],
        "tool_output": [
            "codex-a/sessions/2026/07/15/rollout-2026-07-15T09-00-00-"
            "0198aaaa-0000-7000-8000-000000000001.jsonl:11"]},
    "claude_explain_keys": ["sessionsWithoutTranscript",
                            "generation.sessionInventory"],
}


def environment(root: pathlib.Path) -> dict[str, str]:
    """The variables that keep a run inside `root`."""
    return {
        "HOME": str(root / "home"),
        "CCTALLY_DATA_DIR": str(root / "data"),
        "CLAUDE_CONFIG_DIR": str(root / "home" / ".claude"),
        "CODEX_HOME": f"{root / 'codex-a'},{root / 'codex-b'}",
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
        "CCTALLY_AS_OF": AS_OF,
        "TZ": "Etc/UTC",
        "NO_COLOR": "1",
        "COLUMNS": "160",
    }


# --- staging and ingest ------------------------------------------------------

def _sign_in(root: pathlib.Path, home: str, login: dict) -> None:
    if home == "claude":
        (root / "home" / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"accountUuid": login["uuid"],
                             "emailAddress": login["email"]}}))
        return

    def part(value):
        return base64.urlsafe_b64encode(
            json.dumps(value).encode()).decode().rstrip("=")
    token = ".".join((part({"alg": "none"}), part({
        "email": login["email"],
        "https://api.openai.com/auth": {
            "chatgpt_account_id": login["uuid"],
            "chatgpt_plan_type": "pro"}}), "sig"))
    (root / home / "auth.json").write_text(json.dumps(
        {"tokens": {"id_token": token}}))


def _place(root: pathlib.Path, name: str, lines: int | None,
           compressed: bool) -> None:
    home, _, rest = name.partition("/")
    target = root / _HOMES[home] / rest
    data = (CORPUS / name).read_bytes()
    if lines is not None:
        data = b"".join(data.splitlines(keepends=True)[:lines])
    if compressed:
        from _codex_zstd_fixtures import zstd_bytes
        target = target.with_name(target.name + ".zst")
        data = zstd_bytes(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Written in place: a file that grows keeps its inode, as a live one does.
    with open(target, "r+b" if target.exists() else "wb") as fh:
        fh.write(data)
    os.utime(target, (_MTIME, _MTIME))


def settle(ns) -> None:
    """Rebuild both providers from the files, so that ids follow path order.

    This is the one place that knows the store. A reader that keeps no old
    store replaces the body by its own way to an index built from nothing.
    """
    import _cctally_transcript_lifecycle as lifecycle

    for provider in ("claude", "codex"):
        filled = lifecycle.run_fill(provider, reason="rebuild")
        if filled.outcome != "published":
            raise RuntimeError(
                f"the {provider} index was not published: {filled}")


def ingest(ns, root: pathlib.Path) -> None:
    """Place the corpus step by step and read it as the product does."""
    layout = json.loads((CORPUS / "layout.json").read_text())
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    os.chmod(data, 0o700)
    # The corpus is older than the retention window; the clock moves on, the
    # corpus does not.
    (data / "config.json").write_text(json.dumps(
        {"conversation": {"retention_days": 0}}))
    for folder in _HOMES.values():
        (root / folder).mkdir(parents=True, exist_ok=True)
    for step in layout["steps"]:
        for home in _HOMES:
            _sign_in(root, home, layout["logins"][step[home]])
        for name, lines in step["files"].items():
            _place(root, name, lines, name in layout["compressed"])
        for provider in ("claude", "codex"):
            seed.ingest_transcripts(ns, provider)
    settle(ns)


# --- identities --------------------------------------------------------------

@contextlib.contextmanager
def _stable_identities(root: pathlib.Path):
    """Let everything that hashes, sorts or measures a path see one root.

    An opaque key hashes the path. An anonymization plan numbers the projects
    in path order and lists the longest name first. The frozen oracle was
    recorded on macOS, where `/home` is a firmlink to
    `/System/Volumes/Data/home`, so corpus `/home/...` paths outside `root`
    take that spelling on hosts where `realpath('/home')` stays `/home`.
    """
    import _cctally_cache as cache
    import _lib_codex_conversation_query as query
    import _lib_conversation_anon as anon
    import _lib_source_identity as identity
    fingerprint, plan = query._source_path_fingerprint, anon.build_anon_plan
    resolve_project = cache._resolve_project_key
    physical = str(root.resolve())

    def logical(value):
        if not value:
            return value
        return value.replace(physical, LOGICAL_ROOT).replace(
            str(root), LOGICAL_ROOT)

    def stable_project_key(project_path, mode, memo):
        key = resolve_project(project_path, mode, memo)
        bucket = key.bucket_path
        if ((bucket == "/home" or bucket.startswith("/home/"))
                and bucket != physical
                and not bucket.startswith(physical + os.sep)):
            return dataclasses.replace(
                key, bucket_path="/System/Volumes/Data" + bucket)
        return key

    query._source_path_fingerprint = lambda value: fingerprint(logical(value))
    anon.build_anon_plan = lambda *, project_roots, home_dirs, usernames: plan(
        project_roots={logical(k): v for k, v in project_roots.items()},
        home_dirs=[logical(h) for h in home_dirs], usernames=usernames)
    cache._resolve_project_key = stable_project_key
    try:
        with identity.identity_path_alias(physical, LOGICAL_ROOT):
            yield
    finally:
        query._source_path_fingerprint = fingerprint
        anon.build_anon_plan = plan
        cache._resolve_project_key = resolve_project


_STORE_STATE = re.compile(
    r'("(?:cache|conversations|configuration|stats|generationId|'
    r'populationDigest)":\s*)"[0-9a-f]{32,64}"')


def _place_names(root: pathlib.Path, text: str) -> str:
    """Name the run's folder by its logical name, and hide store states.

    `explain` prints fingerprints of the stores it read. They cover raw rows,
    file times included, so they say nothing about the answer.
    """
    text = _STORE_STATE.sub(r'\1"<store state>"', text)
    for spelling in {str(root.resolve()), str(root)}:
        text = text.replace(spelling, LOGICAL_ROOT)
    return text


# --- requests ----------------------------------------------------------------

class _Server(socketserver.ThreadingTCPServer):
    """Answers in the context of the thread that started it."""

    def __init__(self, handler):
        self._context = contextvars.copy_context()
        super().__init__(("127.0.0.1", 0), handler)

    def process_request_thread(self, request, client_address):
        self._context.copy().run(
            super().process_request_thread, request, client_address)


@contextlib.contextmanager
def _dashboard(ns):
    handler = ns["DashboardHTTPHandler"]
    handler.snapshot_ref = ns["_SnapshotRef"](ns["DataSnapshot"](
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc),
        percent_milestones=[], weekly_history=[], weekly_periods=[],
        monthly_periods=[], blocks_panel=[], daily_panel=[]))
    handler.hub = ns["SSEHub"]()
    handler.sync_lock = threading.Lock()
    handler.run_sync_now = staticmethod(lambda: None)
    handler.cctally_host = "127.0.0.1"
    handler.cctally_expose_transcripts = False
    handler.no_sync = True
    server = _Server(handler)
    thread = start(server)
    try:
        yield server.server_address[1]
    finally:
        stop(server, thread)


class _Asker:
    def __init__(self, ns, root: pathlib.Path, port: int):
        self.ns, self.root, self.port = ns, root, port
        self.answers: dict[str, dict] = {name: {} for name in SURFACES}

    def get(self, surface: str, target: str, label: str | None = None,
            **query) -> object:
        """Ask one route, record the answer and return its decoded body.

        `label` names an answer whose request holds a cursor: a cursor may
        carry a row id, which another store numbers differently.
        """
        if query:
            target += "?" + urllib.parse.urlencode(query, doseq=True)
        conn = HTTPConnection("127.0.0.1", self.port,
                              timeout=PRESENCE_BACKSTOP_SECONDS)
        try:
            conn.request("GET", target)
            response = conn.getresponse()
            raw = response.read()
            kind = (response.getheader("Content-Type") or "").partition(";")[0]
        finally:
            conn.close()
        if kind == "application/json":
            body = json.loads(_place_names(self.root, raw.decode("utf-8")))
        elif kind.startswith("text/"):
            body = _place_names(self.root, raw.decode("utf-8")).split("\n")
        else:
            body = {"base64": base64.b64encode(raw).decode()}
        if surface == "payload" and response.status == 404:
            return body     # a block that has no payload of this kind
        self.answers[surface][label or target] = {
            "status": response.status, "type": kind, "body": body}
        return body

    def command(self, surface: str, *argv: str) -> object:
        """Run one command in this process and record what it prints."""
        # A command may write bytes, so its output needs a buffer below it.
        out, err = (io.TextIOWrapper(io.BytesIO(), encoding="utf-8",
                                     newline="", write_through=True)
                    for _ in range(2))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = self.ns["main"](list(argv))
            except SystemExit as exc:
                code = exc.code
        text = _place_names(self.root, out.buffer.getvalue().decode("utf-8"))
        body = json.loads(text) if "--json" in argv else text.split("\n")
        self.answers[surface]["$ cctally " + " ".join(argv)] = {
            "status": code, "body": body,
            "stderr": _place_names(self.root, err.buffer.getvalue().decode("utf-8")).split("\n")}
        return body


def _path(conversation: str, leaf: str = "") -> str:
    quoted = urllib.parse.quote(conversation, safe="")
    return f"/api/conversation/{quoted}" + (f"/{leaf}" if leaf else "")


def _walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


_SORTS = ("recent", "oldest", "cost", "messages", "project")
_KINDS = ("all", "prompts", "assistant", "tools", "thinking")
#: One word per indexed column, one in all of them, a word that needs quoting,
#: a word in a title or a path only, and a word that is nowhere.
_WORDS = ("quokka", "wombat", "numbat", "kestrel", "ocelot", "axolotl",
          "pangolin", "naïve café", "reset", "counter.md", "tables.sql",
          "nowhere-at-all")


def _rail(ask: _Asker, accounts: dict[str, list[str]]) -> None:
    for sort in _SORTS:
        ask.get("rail", "/api/conversations", sort=sort, limit=500)
    for offset in (0, 7, 14):
        ask.get("rail", "/api/conversations", limit=7, offset=offset)
    ask.get("rail", "/api/conversations", limit=3, selected="t-resumed")
    for query in (
            {"date_from": "2026-06-21", "date_to": "2026-06-24"},
            {"projects": "app"}, {"cost_min": "0.5"},
            {"cost_min": "0.01", "cost_max": "0.2"}, {"rebuild_min": "1"},
            {"models": "sonnet"}, {"models": "opus,haiku"},
            {"models": "sonnet", "projects": "app",
             "date_from": "2026-07-01"}):
        ask.get("rail", "/api/conversations", limit=500, **query)
    ask.get("facets", "/api/conversations/facets")
    for source in ("claude", "codex"):
        cursor, number = None, 0
        while number == 0 or cursor:
            number += 1
            page = ask.get(
                "rail", "/api/conversations", f"rail {source} page {number}",
                source=source, limit=9,
                **({"cursor": cursor} if cursor else {}))
            cursor = page["page"]["cursor"]
        ask.get("facets", "/api/conversations/facets", source=source)
        facets = ask.answers["facets"][
            f"/api/conversations/facets?source={source}"]["body"]["facets"]
        for model in facets["models"]:
            name = model["model"]
            ask.get("rail", "/api/conversations", source=source, limit=100,
                    model=name)
            for account in accounts[source]:
                ask.get("rail", "/api/conversations", source=source,
                        limit=100, model=name, account=account)
        for project in facets["projects"]:
            ask.get("rail", "/api/conversations", source=source, limit=100,
                    project_key=project["project_key"])
        for account in accounts[source]:
            ask.get("rail", "/api/conversations", source=source, limit=100,
                    account=account)
            ask.get("facets", "/api/conversations/facets", source=source,
                    account=account)


def _conversation(ask: _Asker, key: str) -> None:
    whole = ask.get("detail", _path(key), limit=500)
    ask.get("outline", _path(key, "outline"))
    ask.get("prompts", _path(key, "prompts"))
    # A Codex conversation is exported whole; one other scope shows the refusal.
    for scope in (("all", "chat") if key.startswith("v1.") else
                  ("all", "chat", "prompts", "recipe")):
        ask.get("export", _path(key, "export"), scope=scope)
    ask.get("export", _path(key, "export"), anonymize="1")
    ask.get("export", _path(key, "anon-map"))
    seen = set()
    for block in _walk(whole):
        tool = block.get("tool_use_id") or (
            block.get("id") if block.get("kind") in ("tool_use", "tool_call")
            else None)
        if isinstance(tool, str) and tool not in seen:
            seen.add(tool)
            for which in ("input", "result"):
                ask.get("payload", _path(key, "payload"), tool_use_id=tool,
                        which=which)
        for opaque in (block.get("block_key"), block.get("event_block_key")):
            if not isinstance(opaque, str) or opaque in seen:
                continue
            seen.add(opaque)
            for which in ("call", "output", "event"):
                ask.get("payload", _path(key, "payload"), block_key=opaque,
                        which=which)
    for item in _walk(whole):
        anchor = item.get("anchor")
        for block in item.get("blocks") or ():
            if not isinstance(block, dict):
                continue
            if block.get("kind") in ("image", "document") and anchor:
                ask.get("media", _path(key, "media"), uuid=anchor["uuid"],
                        index=block["index"])
            result = block.get("result") or {}
            for media in (block.get("media") or []) + (
                    result.get("media") or [] if isinstance(result, dict)
                    else []):
                ask.get("media", _path(key, "media"),
                        tool_use_id=block.get("tool_use_id")
                        or block.get("id"), index=media["index"])


def _paged(ask: _Asker, key: str) -> None:
    """Read one conversation page by page, from the front and from the end."""
    forward = ("next_after", "after")
    backward = ("prev_before", "before")
    for way, names, first in (("after", forward, {}),
                              ("before", backward, {"tail": 1})):
        query, number = first, 0
        while query is not None:
            number += 1
            page = ask.get("detail", _path(key),
                           f"{_path(key)} {way} page {number}",
                           limit=12, **query)["page"]
            cursor = next((page[n] for n in names if page.get(n)), None)
            query = None if cursor is None else {way: cursor}


def _find(ask: _Asker, key: str) -> None:
    for word in ("quokka", "wombat", "numbat", "kestrel", "step 1"):
        for kind in _KINDS:
            ask.get("find", _path(key, "find"), q=word, kind=kind)
    ask.get("find", _path(key, "find"), q="KESTREL", case="1")
    ask.get("find", _path(key, "find"), q="k[a-z]+l\\b", regex="1")
    ask.get("find", _path(key, "find"), q="(", regex="1")


def _search(ask: _Asker, accounts: dict[str, list[str]]) -> None:
    route = "/api/conversation/search"
    for word in _WORDS:
        for kind in (*_KINDS, "title", "files"):
            ask.get("search", route, q=word, kind=kind)
            for source in ("claude", "codex"):
                ask.get("search", route, q=word, kind=kind, source=source)
        for source in ("claude", "codex"):
            for account in accounts[source]:
                ask.get("search", route, q=word, source=source,
                        account=account)
    for source in ("claude", "codex"):
        cursor = None
        for number in range(1, 5):
            page = ask.get("search", route, f"search {source} page {number}",
                           q="step", source=source, limit=5,
                           **({"cursor": cursor} if cursor else {}))
            cursor = page["page"].get("cursor")
            if not cursor:
                break
    ask.get("search", route, q="step", limit=5, offset=5)
    for extra in ((), ("--model", "sonnet"), ("--project", "app"),
                  ("--source", "codex"), ("--kind", "tools")):
        ask.command("search", "transcript", "search", "kestrel", *extra,
                    "--json")
        ask.command("search", "transcript", "search", "kestrel", *extra)


def collect(ns, root: pathlib.Path) -> dict[str, dict]:
    """Ingest the corpus under `root` and return every surface's answers."""
    with _stable_identities(root):
        ingest(ns, root)
        with _dashboard(ns) as port:
            ask = _Asker(ns, root, port)
            layout = json.loads((CORPUS / "layout.json").read_text())
            accounts = _account_keys(layout)
            _rail(ask, accounts)
            claude = [row["session_id"] for row in ask.answers["rail"][
                "/api/conversations?sort=oldest&limit=500"]["body"][
                    "conversations"]]
            codex = sorted({
                row["conversation_key"]
                for request, answer in ask.answers["rail"].items()
                if "source=codex" in request
                for row in answer["body"].get("rows", ())})
            for key in (*claude, *codex):
                _conversation(ask, key)
            qualified = [_claude_key(sid) for sid in claude]
            for key in qualified:
                ask.get("detail", _path(key), limit=500)
                ask.get("outline", _path(key, "outline"))
            for key in (*claude, *qualified, *codex):
                items = ask.answers["detail"][
                    _path(key) + "?limit=500"]["body"]["items"]
                if len(items) > 24:
                    _paged(ask, key)
            # The conversations whose text holds the words below.
            wordy = [key for key in codex if any(
                word in json.dumps(ask.answers["detail"][
                    _path(key) + "?limit=500"]) for word in _WORDS[:3])]
            for key in ("t-search", _claude_key("t-search"), "t-long",
                        *wordy):
                _find(ask, key)
            shared = [row["conversation_key"] for row in ask.answers["rail"][
                "/api/conversations?source=codex&limit=100&account="
                + accounts["codex"][1]]["body"]["rows"]]
            for key, source in (("t-accounts", "claude"),
                                (_claude_key("t-accounts"), "claude"),
                                *((key, "codex") for key in shared)):
                for account in accounts[source]:
                    for surface in ("detail", "outline"):
                        ask.get(surface, _path(
                            key, "" if surface == "detail" else surface),
                            account=account)
            _search(ask, accounts)
            for key in ("t-search", "t-media", "t-compact", *wordy):
                ask.command("export", "transcript", "export", key)
                ask.command("export", "transcript", "export", key, "--raw",
                            "--scope", "chat")
            for source in ("claude", "codex", "all"):
                for window in (
                        ("2026-07-10T00:00:00Z", "2026-07-11T00:00:00Z"),
                        ("2026-07-12T00:00:00Z", "2026-07-13T00:00:00Z"),
                        ("2026-07-14T00:00:00Z", "2026-07-21T00:00:00Z"),
                        ("2026-07-25T00:00:00Z", "2026-07-26T00:00:00Z")):
                    ask.command("explain", "explain", "--source", source,
                                "--start-at", window[0], "--end-at",
                                window[1], "--json")
    return ask.answers


def _account_keys(layout: dict) -> dict[str, list[str]]:
    """Each provider's account keys in the order of the logins."""
    import _lib_accounts
    keys: dict[str, list[str]] = {"claude": [], "codex": []}
    for name, login in sorted(layout["logins"].items()):
        provider = name.partition("-")[0]
        natural = login["uuid"] if provider == "claude" else (
            login["uuid"] + "\0" + login["email"])
        keys[provider].append(_lib_accounts.account_key(provider, natural))
    return {name: [*found, "unattributed"] for name, found in keys.items()}


def _claude_key(session_id: str) -> str:
    import _lib_conversation_dispatch
    return _lib_conversation_dispatch._mint_claude_conversation_key(session_id)


# --- files and comparison ----------------------------------------------------

def write_answers(answers: dict[str, dict], out: pathlib.Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for surface, asked in answers.items():
        (out / f"{surface}.json").write_text(
            json.dumps(asked, ensure_ascii=False, sort_keys=True, indent=1)
            + "\n", encoding="utf-8")


def read_oracle(folder: pathlib.Path = ORACLE) -> dict[str, dict]:
    return {name: json.loads((folder / f"{name}.json").read_text("utf-8"))
            for name in SURFACES}


_ID_FIELDS = {tuple(name.split("."))
              for name in ALLOWED["anchor_id"]["id_fields"]}
_TIMES = ALLOWED["equal_timestamps"]["timestamp_keys"]
_HEADING_TIME = re.compile(
    r"^#{1,6} .*\b(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)$")
_ABSENT = object()


def _original(place: str) -> str:
    """The text of one line of the corpus."""
    name, _, number = place.rpartition(":")
    payload = json.loads((CORPUS / name).read_text("utf-8").split("\n")[
        int(number) - 1])["payload"]
    text = payload.get("message") or payload.get("output")
    return text or "".join(part["text"] for part in payload["content"])


def _with_whole_texts(surface: str, answer: dict) -> dict:
    """A recorded answer as the reader has to give it now: with the whole text
    of each message in `cut_texts`, and with the mark behind the tool output.
    Everything else stays as it was recorded. The two messages begin with the
    same 16,000 characters, so they are taken in their order."""
    messages, outputs = ([(text[:16000], text) for text in map(_original, places)]
                         for places in ALLOWED["cut_texts"].values())

    def block(value):
        if isinstance(value, list):
            return [block(one) for one in value]
        if not isinstance(value, dict):
            return value
        if value.get("detail") == {"truncated": True}:
            for cut, text in messages:
                if value.get("text") == cut:
                    messages.remove((cut, text))
                    return {**value, "text": text, "detail": None}
        return {key: block(one) for key, one in value.items()}

    if surface == "detail":
        return block(answer)
    body = answer.get("body")
    if surface != "export" or not isinstance(body, list):
        return answer
    text = "\n".join(body)
    for cut, whole in messages:
        text = text.replace(f"\n{cut}\n", f"\n{whole}\n", 1)
    for cut, _whole in outputs:
        fence = f"```\n{cut.strip()}\n```"
        text = text.replace(fence, f"{fence}\n… [truncated]")
    return {**answer, "body": text.split("\n")}


def _without_session_counts(surface: str, answer: dict) -> dict:
    """An answer of `explain` without the keys in `claude_explain_keys`. Such a
    key in another provider's result stays and is reported."""
    body = answer.get("body")
    if surface != "explain" or not isinstance(body, dict):
        return answer
    results = []
    for result in body.get("results", ()):
        if result["source"] == "claude":
            result = copy.deepcopy(result)
            for name in ALLOWED["claude_explain_keys"]:
                *parents, key = name.split(".")
                holder = result
                for parent in parents:
                    holder = holder.get(parent) or {}
                holder.pop(key, None)
        results.append(result)
    return {**answer, "body": {**body, "results": results}}


def _time(entry):
    if isinstance(entry, dict):
        return next((entry[k] for k in _TIMES if entry.get(k)), None)
    if isinstance(entry, list) and entry and isinstance(entry[0], str):
        found = _HEADING_TIME.match(entry[0])
        return found and found[1]
    return None


def _sections(lines: list[str]) -> list[list[str]]:
    """Cut a Markdown export at the headings that carry a time."""
    parts: list[list[str]] = [[]]
    for line in lines:
        if _HEADING_TIME.match(line):
            parts.append([])
        parts[-1].append(line)
    return parts


def _with_widened_patterns(want: list, got: list) -> list:
    """The recorded patterns as the reader has to give them now."""
    out = []
    for entry in want:
        if entry["name"] not in ALLOWED["widened_patterns"]:
            out.append(entry)
            continue
        for now in [*got[len(out):], entry, entry][:2]:
            source = now.get("source")
            out.append({**entry, "source": source}
                       if isinstance(source, str) else entry)
    return out


class _Comparison:
    def __init__(self):
        self.problems: list[str] = []
        self.ids: list[tuple[int, int]] = []

    def values(self, want, got, where: str, field: tuple = ()) -> None:
        if field in _ID_FIELDS and type(want) is type(got) is int:
            self.ids.append((want, got))
        elif (field[-1:] and field[-1] in ALLOWED["dated_fields"]
              and type(want) is type(got) is str):
            return
        elif isinstance(want, dict) and isinstance(got, dict):
            for key in sorted(want.keys() | got.keys()):
                if key not in want and key in ALLOWED["state_fields"]:
                    continue
                self.values(want.get(key, _ABSENT), got.get(key, _ABSENT),
                            f"{where}.{key}", (*field[-1:], key))
        elif isinstance(want, list) and isinstance(got, list):
            if field[-1:] == ("patterns",):
                want = _with_widened_patterns(want, got)
            self.lists(want, got, where)
        elif type(want) is not type(got) or want != got:
            def show(value):
                return "absent" if value is _ABSENT else repr(value)[:200]
            self.problems.append(
                f"{where}: expected {show(want)}, got {show(got)}")

    def lists(self, want: list, got: list, where: str) -> None:
        if len(want) != len(got):
            self.problems.append(
                f"{where}: expected {len(want)} entries, got {len(got)}")
            return
        start = 0
        while start < len(want):
            end = start + 1
            time = _time(want[start])
            while time and end < len(want) and _time(want[end]) == time:
                end += 1
            rest = list(range(start, end))
            for index in range(start, end):
                match = rest[0]
                if len(rest) > 1:
                    match = next((i for i in rest if not self._differs(
                        want[index], got[i])), match)
                rest.remove(match)
                self.values(want[index], got[match], f"{where}[{index}]")
            start = end

    @staticmethod
    def _differs(want, got) -> bool:
        trial = _Comparison()
        trial.values(want, got, "")
        return bool(trial.problems)

    def finish(self, where: str) -> None:
        """An id stands for one record on both sides."""
        there, back = {}, {}
        for want, got in self.ids:
            if there.setdefault(want, got) != got or \
                    back.setdefault(got, want) != want:
                self.problems.append(
                    f"{where}: id {want} is answered as {got} in one place "
                    "and differently in another")
                return


def compare(expected: dict[str, dict], actual: dict[str, dict]) -> list[str]:
    """Every difference that `ALLOWED` does not name, one line each."""
    problems = []
    for surface in SURFACES:
        want, got = expected.get(surface, {}), actual.get(surface, {})
        for request in sorted(want.keys() | got.keys()):
            where = f"{surface}: {request}"
            if request not in want or request not in got:
                problems.append(f"{where}: answered only by the "
                                + ("oracle" if request in want else "reader"))
                continue
            one = dict(_with_whole_texts(surface, want[request]))
            two = dict(_without_session_counts(surface, got[request]))
            if all(isinstance(side.get("body"), list) for side in (one, two)):
                one["body"], two["body"] = (
                    _sections(side["body"]) for side in (one, two))
            work = _Comparison()
            work.values(one, two, where)
            work.finish(where)
            problems += work.problems
    return problems


def main(out: pathlib.Path) -> int:
    with tempfile.TemporaryDirectory(prefix="transcript-oracle-") as scratch:
        root = pathlib.Path(scratch).resolve()
        for folder in ("home", "data"):
            (root / folder).mkdir()
        # Before anything of cctally is imported: it binds its paths at import.
        os.environ.update(environment(root))
        time.tzset()
        from _script_loader import load_script_module
        write_answers(collect(load_script_module().__dict__, root), out)
    return 0


if __name__ == "__main__":
    # cctally starts its background workers by running `sys.argv[0]` again with
    # the worker's name. That is this script here, so it answers only to `--out`:
    # taking the name for a folder would start one run after another.
    if len(sys.argv) != 3 or sys.argv[1] != "--out":
        raise SystemExit(2)
    raise SystemExit(main(pathlib.Path(sys.argv[2])))
