import json
import pathlib
import sqlite3
import sys
from types import SimpleNamespace

import pytest


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))

import _cctally_cache as cache
import _lib_codex_conversation_query as codex_query
import _lib_conversation_query as claude_query
import _transcript_seed as seed
from _transcript_store import (
    CodexStore, _loaded, new_store, store_conn as _conn, stores)
from conftest import load_script, redirect_paths


ACCOUNT_A = "a" * 32
ACCOUNT_B = "b" * 32


def _open_scoped_fixture(account_key: str):
    """One conversation of two accounts in one file, read as ``account_key``."""
    c = _conn()
    for name, account, minute, cost, tokens in (
            ("alpha", ACCOUNT_A, 0, 1.25, 10), ("bravo", ACCOUNT_B, 1, 9.75, 30)):
        letter = name[0]
        stamp = f"2026-08-04T10:0{minute}:00Z"
        c.message(session_id="shared-session", uuid=f"uuid-{letter}",
                  source_path="shared.jsonl", timestamp_utc=stamp,
                  entry_type="assistant", text=f"{name} private message",
                  model="claude-opus-4-8", msg_id=f"msg-{letter}",
                  req_id=f"req-{letter}", cwd=f"/work/{name}",
                  account_key=account)
        c.cost(source_path="shared.jsonl", timestamp_utc=stamp,
               model="claude-opus-4-8", msg_id=f"msg-{letter}",
               req_id=f"req-{letter}", inp=tokens, out=tokens + 10,
               cost_usd_raw=cost, account_key=account)
    c.publish()
    accounting = c.accounting()
    try:
        accounting.execute(
            "INSERT OR REPLACE INTO session_files "
            "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at,"
            " session_id,project_path,account_key) VALUES(?,?,?,?,?,?,?,?)",
            (str(c.path("shared.jsonl")), 20, 1, 20, "2026-08-04T10:01:00Z",
             "shared-session", "/Users/bravo/private-project", ACCOUNT_B))
        accounting.commit()
    finally:
        accounting.close()
    return c.scoped(account_key)


def test_account_scope_filters_every_claude_leaf_in_shared_conversation():
    conn = _open_scoped_fixture(ACCOUNT_A)
    try:
        browse = claude_query.list_conversations(conn)
        assert [row["session_id"] for row in browse["conversations"]] == [
            "shared-session"
        ]
        assert browse["conversations"][0]["msg_count"] == 1
        assert browse["conversations"][0]["cost_usd"] == 1.25
        assert browse["conversations"][0]["project_label"] == "alpha"

        detail = claude_query.get_conversation(conn, "shared-session")
        assert detail is not None
        rendered = str(detail)
        assert "alpha private message" in rendered
        assert "bravo private message" not in rendered
        assert detail["cost_usd"] == 1.25

        outline = claude_query.get_conversation_outline(conn, "shared-session")
        assert outline is not None
        assert "alpha private message" in str(outline)
        assert "bravo private message" not in str(outline)

        exported = claude_query.get_conversation_export(
            conn, "shared-session", "all"
        ).markdown
        assert "alpha private message" in exported
        assert "bravo private message" not in exported

        search_a = claude_query.search_conversations(
            conn, "alpha private", fts_available=False
        )
        search_b = claude_query.search_conversations(
            conn, "bravo private", fts_available=False
        )
        assert search_a["total"] == 1
        assert search_b["total"] == 0

        find_b = claude_query.find_in_conversation(
            conn, "shared-session", "bravo private", fts_available=False
        )
        assert find_b is not None
        assert find_b["total"] == 0

        from _lib_conversation_anon import plan_to_wire
        anon_wire = json.dumps(plan_to_wire(
            claude_query.build_anon_plan_for_db(
                conn, home_dir="/Users/alpha"
            )
        ))
        assert "/Users/bravo/private-project" not in anon_wire
        assert "/work/bravo" not in anon_wire
    finally:
        conn.close()


def test_account_b_scope_excludes_account_a_from_same_session():
    conn = _open_scoped_fixture(ACCOUNT_B)
    try:
        detail = claude_query.get_conversation(conn, "shared-session")
        assert detail is not None
        rendered = str(detail)
        assert "bravo private message" in rendered
        assert "alpha private message" not in rendered
        assert detail["cost_usd"] == 9.75
    finally:
        conn.close()


# --- #1073: model chips on an account-scoped connection ----------------------
# Rows per session, in timestamp order: (account_key, model, text). The two
# shared sessions put their halves in opposite insertion orders, n1 and u1 use
# the two stored unattributed spellings, and m1 mixes both spellings (with
# different families) with an A row.
_UNATTRIBUTED = "unattributed"
_SCOPED_MODEL_ROWS = (
    ("a1", ((ACCOUNT_A, "claude-opus-4-6", "zephyr tail poll"),
            (ACCOUNT_A, "claude-opus-4-7", "patched the cursor"))),
    ("a2", ((ACCOUNT_A, "claude-sonnet-4-6", "release notes"),
            (ACCOUNT_A, "claude-haiku-4-5", "zephyr section"))),
    ("a3", ((ACCOUNT_A, "claude-sonnet-4-6", "rename helpers"),)),
    ("b1", ((ACCOUNT_B, "claude-opus-4-6", "zephyr budget"),)),
    ("b2", ((ACCOUNT_B, "claude-haiku-4-5", "zephyr garden"),)),
    ("s1", ((ACCOUNT_A, "claude-sonnet-4-6", "zephyr run one"),
            (ACCOUNT_B, "claude-opus-4-6", "zephyr run two"))),
    ("s2", ((ACCOUNT_B, "claude-haiku-4-5", "zephyr inventory"),
            (ACCOUNT_A, "claude-opus-4-7", "finish inventory"))),
    ("n1", ((None, "claude-opus-4-6", "zephyr packing"),)),
    ("u1", ((_UNATTRIBUTED, "claude-haiku-4-5", "zephyr receipts"),)),
    ("m1", ((None, "claude-sonnet-4-6", "zephyr checklist"),
            (_UNATTRIBUTED, "claude-fable-5", "tighten checklist"),
            (ACCOUNT_A, "claude-opus-4-6", "review at work"))),
)
_SCOPE_KEYS = {"A": ACCOUNT_A, "B": ACCOUNT_B, "unattributed": _UNATTRIBUTED}
_SCOPE_STORED = {"A": {ACCOUNT_A}, "B": {ACCOUNT_B},
                 "unattributed": {None, _UNATTRIBUTED}}

def _open_scoped_model_fixture(account_key: str):
    """The #1073 conversations, read as ``account_key``."""
    c = _conn()
    minute = 0
    for sid, messages in _SCOPED_MODEL_ROWS:
        for n, (account, model, text) in enumerate(messages, start=1):
            c.message(session_id=sid, uuid=f"uuid-{sid}-{n}",
                      source_path=f"{sid}.jsonl",
                      timestamp_utc="2026-08-04T10:%02d:00Z" % minute,
                      entry_type="assistant", text=text, model=model,
                      msg_id=f"msg-{sid}-{n}", req_id=f"req-{sid}-{n}",
                      cwd="/work/models", account_key=account)
            minute += 1
    return c.scoped(account_key)


def _stored_account_by_uuid():
    return {
        f"uuid-{sid}-{n}": account
        for sid, messages in _SCOPED_MODEL_ROWS
        for n, (account, _model, _text) in enumerate(messages, start=1)
    }


def _browse_sessions(conn, families):
    page = claude_query.list_conversations(conn, limit=200, models=families)
    return {row["session_id"] for row in page["conversations"]}


def _model_facet_count(conn, family):
    facets = claude_query.list_conversation_facets(conn)
    counts = {entry["family"]: entry["count"] for entry in facets["models"]}
    return counts.get(family, 0)


def _assert_scoped_search(conn, scope, families, hits):
    result = claude_query.search_conversations(
        conn, "zephyr", limit=200, models=families, fts_available=False)
    assert {hit["session_id"] for hit in result["hits"]} == hits
    stored = _stored_account_by_uuid()
    for hit in result["hits"]:
        assert stored[hit["uuid"]] in _SCOPE_STORED[scope], hit


_SCOPED_MODEL_CASES = [
    ("A", ["opus"], {"a1", "s2", "m1"}, {"a1"}),
    ("A", ["sonnet"], {"a2", "a3", "s1"}, {"a2", "s1"}),
    ("A", ["haiku"], {"a2"}, {"a2"}),
    ("A", ["opus", "haiku"], {"a1", "a2", "s2", "m1"}, {"a1", "a2"}),
    ("B", ["opus"], {"b1", "s1"}, {"b1", "s1"}),
    ("B", ["haiku"], {"b2", "s2"}, {"b2", "s2"}),
    ("B", ["sonnet"], set(), set()),
    ("unattributed", ["opus"], {"n1"}, {"n1"}),
    ("unattributed", ["haiku"], {"u1"}, {"u1"}),
    ("unattributed", ["sonnet"], {"m1"}, {"m1"}),
    ("unattributed", ["fable"], {"m1"}, {"m1"}),
]


@pytest.mark.parametrize("scope,families,browse,hits", _SCOPED_MODEL_CASES[:3])
def test_scoped_model_chip_matches_in_scope_families(
        scope, families, browse, hits):
    """Accuracy (#1073): under an account focus a model chip must answer, not
    raise ``no such index`` through the scoper's TEMP view, and must match a
    session only through its in-scope messages: a shared session's other
    half, or the other unattributed spelling's family, must never leak a
    session or a hit into the scope. The chip's session set must equal the
    scoped facet count, so the popover number matches the rows it yields."""
    conn = _open_scoped_model_fixture(_SCOPE_KEYS[scope])
    try:
        assert _browse_sessions(conn, families) == browse
        if len(families) == 1:
            assert _model_facet_count(conn, families[0]) == len(browse)
        _assert_scoped_search(conn, scope, families, hits)
    finally:
        conn.close()


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """Rollouts that several logins wrote, one after the other.

    ``codex.wrote(account, native, *rows)`` appends to the rollout of a thread
    while `account` is signed in, reads it, and returns the conversation's key.
    A later record of the same thread therefore belongs to the login of its
    own time."""
    redirect_paths(load_script(), monkeypatch, tmp_path / "data")
    store, homes, rows_of = CodexStore(), [], {}

    def wrote(account, native, *rows, home="codex"):
        folder = tmp_path / home
        folder.mkdir(exist_ok=True)
        if folder not in homes:
            homes.append(folder)
            monkeypatch.setenv("CODEX_HOME", ",".join(map(str, homes)))
        seed.sign_in_codex(folder, account)
        rows_of.setdefault(native, []).extend(rows)
        seed.write_codex_rollout(
            folder, rows_of[native], native_id=native,
            started="2026-08-04T10:00:00Z")
        store.scoped(None).sync()
        return store.execute(
            "SELECT conversation_key FROM codex_conversation_threads "
            "WHERE native_thread_id = ?", (native,)).fetchone()[0]

    store.wrote = wrote
    yield store
    store.close()


ALICE_DIR = "/Users/alice/account-a-project"
BRAVO_DIR = "/Users/bravo/foreign-word"
SHARED = "0199aaaa-bbbb-7ccc-8ddd-00000000aaaa"
OTHER = "0199aaaa-bbbb-7ccc-8ddd-00000000bbbb"


def _codex_account(name):
    from test_codex_bounded_ingest import _expected_key
    return _expected_key(name, f"{name}@example.com")


def _in_dir(cwd, native, minute=0):
    return {"type": "session_meta", "timestamp": f"2026-08-04T10:0{minute}:00Z",
            "payload": {"id": native, "cwd": cwd, "source": "cli",
                        "thread_source": "user"}}


def _says(text, minute):
    return {"kind": "assistant", "text": text,
            "timestamp_utc": f"2026-08-04T10:0{minute}:01Z"}


def _codex_plan(store, home_dir="/Users/operator"):
    from _lib_conversation_anon import plan_to_wire
    result = claude_query.build_anon_plan_for_sources(
        store, home_dir=home_dir, sources={"codex"})
    return result, json.dumps(plan_to_wire(result.plan))


@pytest.mark.parametrize("account, own, other", [
    ("alpha", "alpha codex private", "bravo codex private"),
    ("bravo", "bravo codex private", "alpha codex private")])
def test_account_scope_filters_every_codex_leaf_in_shared_conversation(
        codex, account, own, other):
    codex.wrote("alpha", SHARED, _in_dir("/work/cctally-dev", SHARED),
                _says("alpha codex private", 1))
    key = codex.wrote("bravo", SHARED, _says("bravo codex private", 2))
    label = ("SELECT project_key, project_label FROM codex_conversation_rollups")
    unscoped = codex.execute(label).fetchall()
    codex.scoped(_codex_account(account))

    browse = codex_query.list_codex_conversations(
        codex, effective_speed="standard")
    assert [row["count"] for row in browse["rows"]] == [1]
    detail = codex_query.get_codex_conversation(
        codex, key, effective_speed="standard")
    assert own in str(detail) and other not in str(detail)
    for words, total in ((own, 1), (other, 0)):
        assert codex_query.search_codex_conversations(
            codex, words, effective_speed="standard")["total"] == total
    markdown = codex_query.get_codex_conversation_export(
        codex, key, effective_speed="standard")["markdown"]
    assert own in markdown and other not in markdown

    # The project is safe to show. Whose folder it is, and where the files
    # are, stays hidden.
    assert unscoped[0][1] == "cctally-dev"
    assert codex.execute(label).fetchall() == unscoped
    for hidden in ("codex_conversation_threads", "codex_source_roots"):
        assert codex.execute(
            f"SELECT COUNT(*) FROM {hidden}").fetchone()[0] == 0


def test_scoped_codex_anon_uses_only_physically_owned_project_paths(codex):
    """The folder of one account in the token map that another one shares."""
    from _lib_conversation_anon import scrub_text

    codex.wrote("alpha", SHARED, _in_dir(ALICE_DIR, SHARED), _says("one", 1))
    codex.wrote("bravo", OTHER, _in_dir(BRAVO_DIR, OTHER), _says("two", 2))
    result, wire = _codex_plan(codex.scoped(_codex_account("alpha")))
    assert ALICE_DIR in wire
    assert BRAVO_DIR not in wire and "foreign-word" not in wire
    assert ALICE_DIR not in scrub_text(ALICE_DIR, result.plan)


def test_scoped_codex_anon_label_follows_the_thread_cwd(codex):
    """#972 §5.8 rule 6. A shared conversation whose thread cwd (and so its
    rollup label) belongs to another account, while this account's own
    session_meta for it names an owned path: the label is not registered for
    that owned path, so another account's project word never enters this
    account's plan. The owned path itself still does."""
    codex.wrote("alpha", SHARED, _in_dir(ALICE_DIR, SHARED), _says("one", 1))
    codex.wrote("bravo", SHARED, _in_dir(BRAVO_DIR, SHARED, 2), _says("two", 3))
    alpha = _codex_account("alpha")
    codex.scoped(alpha)
    assert codex.execute(
        "SELECT project_label FROM temp.codex_conversation_rollups"
        ).fetchall() == [("foreign-word",)]
    owned, _ambiguous, _undecodable = claude_query._scoped_codex_anon_paths(
        codex, alpha)
    assert owned == {ALICE_DIR: frozenset()}
    _result, wire = _codex_plan(codex)
    assert ALICE_DIR in wire
    assert "foreign-word" not in wire


def test_scoped_codex_anon_refuses_thread_path_from_other_account(codex):
    """The words of one account name the folder that only the other one's
    session record proves. A copy without that folder must not be made."""
    codex.wrote("alpha", SHARED, _in_dir(ALICE_DIR, SHARED), _says("one", 1))
    codex.wrote("bravo", SHARED, _says("two", 2))
    result, wire = _codex_plan(codex.scoped(_codex_account("bravo")))
    assert result.undecodable_cwd_rows == 0
    assert result.ambiguous_cwd_rows > 0
    assert ALICE_DIR not in wire


def test_scoped_codex_anon_refuses_root_path_owned_as_foreign_cwd(
        codex, tmp_path):
    """The Codex folder of one account is the project of another one. Its
    name must not come back through the folder."""
    root = str(tmp_path / "codex")
    codex.wrote("alpha", SHARED, _in_dir(ALICE_DIR, SHARED), _says("one", 1))
    codex.wrote("bravo", OTHER, _in_dir(root, OTHER), _says("two", 2),
                home="codex-b")
    result, wire = _codex_plan(codex.scoped(_codex_account("alpha")))
    assert ALICE_DIR in wire
    assert result.ambiguous_cwd_rows > 0
    assert root not in wire


def test_scoped_codex_anon_refuses_failed_root_path_read(codex):
    """An unreadable root must abort the plan before any token map is served."""
    codex.wrote("alpha", SHARED, _in_dir(ALICE_DIR, SHARED), _says("one", 1))
    codex.write("UPDATE codex_source_roots "
                "SET canonical_root_path = CAST(x'ff' AS TEXT)")
    with pytest.raises(sqlite3.OperationalError):
        _codex_plan(codex.scoped(_codex_account("alpha")))


def test_scoped_anon_preserves_caller_home_identity_scrub():
    """Account scoping must not drop the caller's home token vocabulary."""
    from _lib_conversation_anon import scrub_text

    conn = _open_scoped_fixture(ACCOUNT_A)
    try:
        result = claude_query.build_anon_plan_for_sources(
            conn, home_dir="/Users/alice", sources={"claude"},
        )
        scrubbed = scrub_text(
            "note in /Users/alice/private-note outside /work/alpha", result.plan,
        )
        assert "/Users/alice" not in scrubbed
        assert "~/private-note" in scrubbed
        assert "/work/alpha" not in scrubbed
    finally:
        conn.close()


# --- which account a record gets when it is read for the first time -----------

@pytest.fixture
def reading(tmp_path, monkeypatch):
    """A folder for each provider and the ingest that reads them."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    projects, home = tmp_path / "claude" / "projects", tmp_path / "codex"
    projects.mkdir(parents=True)
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(home))
    import _cctally_transcript_index as ingest
    return SimpleNamespace(ns=ns, ingest=ingest, projects=projects, home=home,
                           cache=ns["_cctally_core"].CACHE_DB_PATH)


def _accounts_of(provider):
    import _lib_transcript_store as transcripts
    conn = transcripts.connect(transcripts.serving_index(provider).path, "ro")
    try:
        if provider == "claude":
            return dict(conn.execute(
                "SELECT uuid, account_key FROM conversation_messages"))
        return {(pathlib.Path(name).name[-10:], at): account
                for name, at, account in conn.execute(
                    "SELECT source_path, timestamp_utc, account_key "
                    "FROM codex_conversation_messages")}
    finally:
        conn.close()


@pytest.mark.parametrize("known", ["keyed", "physical", "timeline"])
def test_a_message_takes_the_account_that_accounting_decided(
        reading, monkeypatch, known):
    """#944: a message filed under the login of the moment it is read, when
    accounting knows better: by its ids, by its bytes when an id is empty, or
    by who was signed in when it was written."""
    import _lib_claude_attribution as K
    monkeypatch.setattr(
        reading.ns["_cctally_core"], "_resolve_active_claude_identity",
        lambda: {"status": "ok", "account_key": "acct-b"})
    at = "2026-06-01T00:00:00Z"
    file = seed.write_claude_transcript(reading.projects, "s1", [{
        "entry_type": "assistant", "uuid": "u1", "timestamp_utc": at,
        "text": "one", "model": "claude-opus-4-8", "msg_id": "m1",
        "req_id": "" if known == "physical" else "r1"}])
    reading.ns["open_cache_db"]().close()
    conn = sqlite3.connect(reading.cache)
    try:
        if known == "timeline":
            conn.execute(
                "INSERT INTO claude_account_timeline (captured_at_utc,"
                " precision_us, account_key, journal_segment, journal_offset)"
                " VALUES (?,1000000,'acct-a','observations-2026-06.jsonl',0)",
                (K.iso_from_us(K.us_from_iso(at) - 60_000_000),))
            conn.execute(
                "INSERT INTO claude_account_timeline (captured_at_utc,"
                " precision_us, account_key, journal_segment, journal_offset)"
                " VALUES (?,1000000,'acct-a','observations-2026-06.jsonl',9)",
                (K.iso_from_us(K.us_from_iso(at) + 60_000_000),))
        else:
            raw = file.read_bytes().rstrip(b"\n")
            loc = K.loc_for(str(file))
            key, form, names = (
                (K.keyed_key("m1", "r1"), K.FORM_KEYED,
                 ("m1", "r1", None, None, None)) if known == "keyed" else
                (K.physical_key(loc, 0, raw), K.FORM_PHYSICAL,
                 (None, None, loc, 0, K.record_sha256(raw))))
            conn.execute(
                "INSERT INTO claude_cost_decisions (decision_key, form,"
                " msg_id, req_id, loc, byte_offset, digest, account_key,"
                " basis, rule, decided_at_utc, journal_segment,"
                " journal_offset) VALUES (?,?,?,?,?,?,?,'acct-a',?,?,?,?,0)",
                (key, form, *names, K.BASIS_FALLBACK, K.RULE_VERSION, at,
                 "observations-2026-06.jsonl"))
        conn.commit()
    finally:
        conn.close()
    reading.ingest.sync_transcripts("claude")
    assert _accounts_of("claude") == {"u1": "acct-a"}


def _said_at(minute):
    return {"kind": "assistant", "text": f"words {minute}",
            "timestamp_utc": f"2026-08-04T10:{minute:02d}:01Z"}


def _rollout(reading, native, *minutes):
    return seed.write_codex_rollout(
        reading.home, [_said_at(minute) for minute in minutes],
        native_id=native, started="2026-08-04T10:00:00Z")


def test_a_rollout_read_before_accounting_takes_the_account_it_will_decide(
        reading, monkeypatch):
    """#1234: the transcript pass can reach bytes that accounting has yet to
    see. A tail under the login of the previous one, a new rollout under no
    account, and a login read once for a pass that runs over a switch."""
    seed.sign_in_codex(reading.home, "alpha")
    _rollout(reading, SHARED, 1)
    seed.ingest_transcripts(reading.ns, "codex")
    alpha, bravo, charlie = map(_codex_account, ("alpha", "bravo", "charlie"))

    seed.sign_in_codex(reading.home, "bravo")
    _rollout(reading, SHARED, 1, 2)
    _rollout(reading, OTHER, 3)
    live = sys.modules["_cctally_cache"]
    login = live._resolve_codex_account_for_root
    asked = []

    def switch_after_the_first_file(root):
        asked.append(login(root))
        seed.sign_in_codex(reading.home, "charlie")
        return asked[-1]

    monkeypatch.setattr(live, "_resolve_codex_account_for_root",
                        switch_after_the_first_file)
    reading.ingest.sync_transcripts("codex")
    early = _accounts_of("codex")
    tail, fresh = (early[(name[-4:] + ".jsonl", at)] for name, at in (
        (SHARED, "2026-08-04T10:02:01Z"), (OTHER, "2026-08-04T10:03:01Z")))
    assert {tail, fresh} == {bravo, charlie}
    assert early[(SHARED[-4:] + ".jsonl", "2026-08-04T10:01:01Z")] == alpha


def test_a_rollout_first_seen_in_the_archive_takes_no_login(reading):
    """#1234: Codex archived the thread before cctally saw it. Old history
    labelled with whoever is signed in now."""
    seed.sign_in_codex(reading.home, "alpha")
    active = _rollout(reading, SHARED, 1)
    archived = _rollout(reading, OTHER, 1)
    (reading.home / "archived_sessions").mkdir()
    archived.rename(reading.home / "archived_sessions" / archived.name)
    reading.ns["open_cache_db"]().close()
    reading.ingest.sync_transcripts("codex")
    seed.ingest_transcripts(reading.ns, "codex")
    at = "2026-08-04T10:01:01Z"
    assert _accounts_of("codex") == {
        (OTHER[-4:] + ".jsonl", at): None,
        (active.name[-10:], at): _codex_account("alpha")}


def test_an_unavailable_cache_attachment_falls_back_to_the_ingest_identity():
    """Detects: a conversation ingest failing, or guessing an account, when
    the cache is not attached."""
    conn = sqlite3.connect(":memory:")
    try:
        fresh = cache._ConversationFreshAccount(conn, "acct-b")
        assert not fresh.usable
        mrow = SimpleNamespace(msg_id="m1", req_id="r1", byte_offset=0,
                               timestamp_utc="2026-06-01T00:00:00Z")
        assert fresh.resolve(mrow, b"{}\n", "a.jsonl") == "acct-b"
    finally:
        conn.close()


# --- #1062: account-scoped title search -------------------------------------
#
# A production-shaped corpus: every title row sits at its OWN byte offset (the
# parsers never emit a title and a message from one line), and every file has
# a cursor row whose `last_byte_offset` is past its last line. Before #1062 the
# scoped title view admitted a title only when a scoped message shared its
# exact `(source_path, byte_offset)`, so on this corpus every scope held zero
# titles, and the view had no `rowid`, so the title FTS join raised and
# degraded to LIKE.

from _fts5_gate import require_fts5  # noqa: E402 — the ONE FTS5 gate

_T_BRACKET = "Review [P1] findings for the tail poll"
# (file, owner, lines). A line is ("msg", session, account, text, ts) or
# ("title", session, title). Owners order the insertion (A first / B first) so
# the title rowids differ between the two orders.
_T_CORPUS = (
    ("a1.jsonl", "A", (
        ("msg", "a1", "A", "alpha opening a1", "2026-08-04T01:00:00Z"),
        ("title", "a1", _T_BRACKET),
        ("msg", "a1", "A", "alpha follow a1", "2026-08-04T01:01:00Z"))),
    ("b1.jsonl", "B", (
        ("msg", "b1", "B", "bravo opening b1", "2026-08-04T02:00:00Z"),
        ("title", "b1", _T_BRACKET),
        ("msg", "b1", "B", "bravo follow b1", "2026-08-04T02:01:00Z"))),
    ("a2.jsonl", "A", (
        ("msg", "a2", "A", "alpha opening a2", "2026-08-04T03:00:00Z"),
        ("title", "a2", "Alpha findings second"))),
    ("b2.jsonl", "B", (
        ("msg", "b2", "B", "bravo opening b2", "2026-08-04T04:00:00Z"),
        ("title", "b2", "Bravo findings second"))),
    # One account resumed across two files, the title in the second.
    ("ar-1.jsonl", "A", (
        ("msg", "ar", "A", "alpha opening ar", "2026-08-04T05:00:00Z"),)),
    ("ar-2.jsonl", "A", (
        ("msg", "ar", "A", "alpha resumed ar", "2026-08-04T05:10:00Z"),
        ("title", "ar", "Alpha resumed findings"))),
    # Mixed A/B in one file: the B message FOLLOWS the title.
    ("mx1.jsonl", "A", (
        ("msg", "mx1", "A", "alpha opening mx1", "2026-08-04T06:00:00Z"),
        ("title", "mx1", "Mixed findings in one file"),
        ("msg", "mx1", "B", "bravo opening mx1", "2026-08-04T06:01:00Z"))),
    # Mixed A/B across a resume: B's messages sit in a second file.
    ("mx2-a.jsonl", "A", (
        ("msg", "mx2", "A", "alpha opening mx2", "2026-08-04T07:00:00Z"),
        ("title", "mx2", "Mixed findings across files"))),
    ("mx2-b.jsonl", "B", (
        ("msg", "mx2", "B", "bravo opening mx2", "2026-08-04T07:05:00Z"),)),
    ("an.jsonl", "A", (
        ("msg", "an", "A", "alpha opening an", "2026-08-04T08:00:00Z"),
        ("title", "an", "Alpha null findings"),
        ("msg", "an", None, "unattributed follow an", "2026-08-04T08:01:00Z"))),
    ("nn.jsonl", "N", (
        ("msg", "nn", None, "unattributed opening nn", "2026-08-04T09:00:00Z"),
        ("title", "nn", "Unattributed findings"))),
    ("orph.jsonl", "N", (("title", "orph", "Orphan findings"),)),
)
_T_ACCOUNTS = {"A": ACCOUNT_A, "B": ACCOUNT_B}
_T_ELIGIBLE = {ACCOUNT_A: {"a1", "a2", "ar"}, ACCOUNT_B: {"b1", "b2"},
               "unattributed": {"nn"}}
_T_MIXED = ("mx1", "mx2", "an")
def _t_build():
    """The corpus, each file in the order that Claude Code wrote it."""
    c = _conn()
    for name, _owner, lines in _T_CORPUS:
        for index, line in enumerate(lines):
            if line[0] == "title":
                c.title(line[1], line[2], name)
                continue
            _kind, sid, account, text, ts = line
            c.message(session_id=sid, uuid=f"{name}:{index}", source_path=name,
                      timestamp_utc=ts, entry_type="human", text=text,
                      cwd="/work/proj", account_key=_T_ACCOUNTS.get(account))
    return c


def _t_title_hits(conn, query, **kw):
    res = claude_query.search_conversations(conn, query, kind="title", **kw)
    return res, [hit["session_id"] for hit in res["hits"]]


def _t_matched(hit):
    return [part["text"] for part in hit["snippet_parts"] if part["match"]]


def test_1062_scoped_title_search_is_fts_with_prefix_highlights_and_order():
    """T2. Detects account-filtered title search degrading to the LIKE path
    (no prefix match, no highlight), returning another order than the
    unscoped search restricted to the account, or marking the literal `[P1]`
    brackets instead of only the FTS match (#1036)."""
    require_fts5()
    c = _t_build()
    _ref, everyone = _t_title_hits(c, "findings")
    owners = {sid: acct for acct, sids in _T_ELIGIBLE.items() for sid in sids}
    real = [owners[s] for s in everyone
            if owners.get(s) in (ACCOUNT_A, ACCOUNT_B)]
    assert sum(x != y for x, y in zip(real, real[1:])) >= 2, (
        "the unscoped order must interleave the accounts, or the order "
        "equality below proves nothing")
    eligible = _T_ELIGIBLE[ACCOUNT_A]
    c.scoped(ACCOUNT_A)
    res, sids = _t_title_hits(c, "findings")
    assert res["mode"] == "fts"
    assert res["total"] == len(eligible)
    assert set(sids) == eligible
    assert sids == [s for s in everyone if s in eligible]
    bracket = next(h for h in res["hits"] if h["session_id"] == "a1")
    assert _t_matched(bracket) == ["findings"]
    assert any("[P1]" in p["text"] and not p["match"]
               for p in bracket["snippet_parts"])

    prefix, prefix_sids = _t_title_hits(c, "findi")
    assert prefix["mode"] == "fts"
    assert prefix_sids == sids

    two, two_sids = _t_title_hits(c, "review find")
    assert two["mode"] == "fts"
    assert two_sids == ["a1"]
    assert _t_matched(two["hits"][0]) == ["Review", "findings"]


def test_1062_mixed_and_foreign_titles_never_cross_a_scope():
    """T3. Detects cross-account AI-title leakage: a mixed session's title
    (another account's message after the title, in a resumed file, or a row
    without an account) admitted into a scope, another account's sessions
    returned, or the scoped fallback title computed from messages outside the
    scope."""
    c = _t_build()
    ai_titles = {line[1]: line[2] for _name, _owner, lines in _T_CORPUS
                 for line in lines if line[0] == "title"}
    _ref, everyone = _t_title_hits(c, "findings", fts_available=False)
    assert set(_T_MIXED) <= set(everyone), (
        "the mixed sessions' titles must match the query unscoped")
    c.scoped(ACCOUNT_A)
    for fts in (None, False):
        _res, sids = _t_title_hits(c, "findings", fts_available=fts)
        assert set(sids) == _T_ELIGIBLE[ACCOUNT_A]
    rail = {row["session_id"]: row["title"] for row in
            claude_query.list_conversations(c)["conversations"]}
    assert set(rail) == _T_ELIGIBLE[ACCOUNT_A] | set(_T_MIXED)
    for sid in _T_MIXED:
        expected = f"alpha opening {sid}"
        assert rail[sid] == expected
        assert claude_query.get_conversation(c, sid)["title"] == expected
        exported = claude_query.get_conversation_export(c, sid, "all").markdown
        assert exported.startswith(f"# {expected}")
        assert ai_titles[sid] not in exported


#: Extra title-bearing sessions for both unattributed spellings, appended to
#: the #1062 corpus after it is built so the #1062 eligibility sets above stay
#: exactly as they are. (session, [(account_key, text)], title)
#: Title-bearing sessions for both unattributed spellings, beside the #1062
#: corpus. (session, [(account_key, text)], title)
_T6_EXTRA = (
    ("lit", [("unattributed", "literal opening lit")], "Literal findings"),
    ("nl", [(None, "null opening nl"), ("unattributed", "literal follow nl")],
     "Null and literal findings"),
    ("al", [(ACCOUNT_A, "alpha opening al"),
            ("unattributed", "literal follow al")], "Alpha literal findings"),
)


@pytest.mark.parametrize("account, titled", [
    (ACCOUNT_A, _T_ELIGIBLE[ACCOUNT_A]),
    ("unattributed", {"nn", "lit", "nl"})], ids=["A", "unattributed"])
def test_scoped_titles_belong_wholly_to_the_account(account, titled):
    """#1068 T6. Accuracy/privacy failure detected: a title shown although its
    session holds a message without an account inside a real account's scope,
    or withheld from a session split across the two unattributed spellings in
    the unattributed scope."""
    c = _t_build()
    for sid, lines, title in _T6_EXTRA:
        for index, (key, text) in enumerate(lines):
            c.message(session_id=sid, uuid=f"{sid}:{index}",
                      source_path=f"{sid}.jsonl", entry_type="human", text=text,
                      timestamp_utc="2026-08-04T11:00:00Z", cwd="/work/proj",
                      account_key=key)
        c.title(sid, title, f"{sid}.jsonl")
    c.scoped(account)
    assert {row[0] for row in c.execute(
        "SELECT session_id FROM conversation_ai_titles")} == titled


# --- #1068: what a scoped list and detail count ------------------------------


def _r_raw(path):
    return sqlite3.connect(str(path))


def _r_set_counter(cache_conn, value):
    cache_conn.execute(
        "INSERT INTO cache_meta(key,value) "
        "VALUES('session_entries_mutation_seq',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(value),))


@pytest.mark.parametrize("change", ["append", "move"])
def test_scoped_detail_sees_change_through_primed_memo(change):
    """#1068 T1/T3. Accuracy failure detected: a scoped detail request served
    from the remembered assembly after the focused account's inputs changed: a
    message that was appended, or an accounting row that moved to another
    account while the transcripts stayed as they were."""
    c = _conn()
    c.message(session_id="pa", uuid="pa-u1", source_path="pa.jsonl",
              timestamp_utc="2026-08-04T01:00:00Z", entry_type="human",
              text="alpha question", account_key=ACCOUNT_A)

    def answer(n, cost, text):
        ids = {"msg_id": f"m{n}", "req_id": f"r{n}", "model": "claude-opus-4-8"}
        stamp = f"2026-08-04T01:0{n}:00Z"
        c.message(session_id="pa", uuid=f"pa-a{n}", source_path="pa.jsonl",
                  timestamp_utc=stamp, entry_type="assistant", text=text,
                  account_key=ACCOUNT_A, **ids)
        c.cost(source_path="pa.jsonl", timestamp_utc=stamp, inp=10, out=5,
               cost_usd_raw=cost, account_key=ACCOUNT_A, **ids)

    answer(1, 1.5, "alpha answer one")
    answer(2, 2.25, "alpha answer two")
    c.scoped(ACCOUNT_A)
    assert claude_query.get_conversation(c, "pa")["cost_usd"] == 3.75
    if change == "append":
        answer(3, 0.5, "alpha late answer")
    else:
        accounting = c.accounting()
        try:
            accounting.execute(
                "UPDATE session_entries SET account_key=?, mutation_seq=99 "
                "WHERE msg_id='m2'", (ACCOUNT_B,))
            _r_set_counter(accounting, 99)
            accounting.commit()
        finally:
            accounting.close()
    second = claude_query.get_conversation(c, "pa")
    assert second["cost_usd"] == (4.25 if change == "append" else 1.5)
    assert ("alpha late answer" in str(second)) == (change == "append")


_UNATTR = "unattributed"
_A, _B = ACCOUNT_A, ACCOUNT_B
# (session, uuid, text, ts, msg_id, req_id, account)
_R_T2_MESSAGES = [
    # pure A, with one turn split across two fragments (a repeated key).
    ("pa", "pa-u", "alpha pure question", "2026-08-04T01:00:00Z", None, None, _A),
    ("pa", "pa-1a", "alpha pure answer", "2026-08-04T01:01:00Z", "m-pa1", "r-pa1", _A),
    ("pa", "pa-1b", "alpha pure answer more", "2026-08-04T01:01:30Z", "m-pa1", "r-pa1", _A),
    ("pa", "pa-2", "alpha pure second", "2026-08-04T01:02:00Z", "m-pa2", "r-pa2", _A),
    ("pb", "pb-u", "bravo pure question", "2026-08-04T02:00:00Z", None, None, _B),
    ("pb", "pb-1", "bravo pure answer", "2026-08-04T02:01:00Z", "m-pb1", "r-pb1", _B),
    # mixed: messages of both accounts.
    ("mx", "mx-u", "alpha mixed question", "2026-08-04T03:00:00Z", None, None, _A),
    ("mx", "mx-1", "alpha mixed answer", "2026-08-04T03:01:00Z", "m-mx1", "r-mx1", _A),
    ("mx", "mx-2", "bravo mixed answer", "2026-08-04T03:02:00Z", "m-mx2", "r-mx2", _B),
    # impure A: every message A, one entry B.
    ("ia", "ia-u", "alpha impure question", "2026-08-04T04:00:00Z", None, None, _A),
    ("ia", "ia-1", "alpha impure answer", "2026-08-04T04:01:00Z", "m-ia1", "r-ia1", _A),
    ("ia", "ia-2", "alpha impure second", "2026-08-04T04:02:00Z", "m-ia2", "r-ia2", _A),
    # reverse-impure B: every message B, one entry A.
    ("rb", "rb-u", "bravo impure question", "2026-08-04T05:00:00Z", None, None, _B),
    ("rb", "rb-1", "bravo impure answer", "2026-08-04T05:01:00Z", "m-rb1", "r-rb1", _B),
    ("rb", "rb-2", "bravo impure second", "2026-08-04T05:02:00Z", "m-rb2", "r-rb2", _B),
    # one turn key held by two sessions.
    ("sh1", "sh1-u", "alpha shared question", "2026-08-04T06:00:00Z", None, None, _A),
    ("sh1", "sh1-1", "alpha shared answer", "2026-08-04T06:01:00Z", "m-sh", "r-sh", _A),
    ("sh2", "sh2-1", "alpha shared resumed", "2026-08-04T06:05:00Z", "m-sh", "r-sh", _A),
    ("sh2", "sh2-2", "alpha shared second", "2026-08-04T06:06:00Z", "m-sh2", "r-sh2", _A),
    # both unattributed spellings.
    ("nn", "nn-u", "null question", "2026-08-04T08:00:00Z", None, None, None),
    ("nn", "nn-1", "null answer", "2026-08-04T08:01:00Z", "m-nn", "r-nn", None),
    ("lt", "lt-1", "literal answer", "2026-08-04T09:01:00Z", "m-lt", "r-lt", _UNATTR),
    ("nl", "nl-u", "null literal question", "2026-08-04T10:00:00Z", None, None, None),
    ("nl", "nl-1", "null literal answer", "2026-08-04T10:01:00Z", "m-nl", "r-nl", _UNATTR),
]
# (msg_id, req_id, cost_usd_raw, account)
_R_T2_ENTRIES = [
    ("m-pa1", "r-pa1", 8.0, _A), ("m-pa2", "r-pa2", 1.0, _A),
    ("m-pb1", "r-pb1", 2.5, _B),
    ("m-mx1", "r-mx1", 0.75, _A), ("m-mx2", "r-mx2", 1.25, _B),
    ("m-ia1", "r-ia1", 0.5, _A), ("m-ia2", "r-ia2", 0.25, _B),
    ("m-rb1", "r-rb1", 3.5, _B), ("m-rb2", "r-rb2", 4.5, _A),
    ("m-sh", "r-sh", 0.125, _A), ("m-sh2", "r-sh2", 0.0625, _A),
    ("m-nn", "r-nn", 1.5, None), ("m-lt", "r-lt", 2.0, _UNATTR),
    ("m-nl", "r-nl", 2.75, None),
]
def test_scoped_list_holds_the_accounts_own_messages_and_costs():
    """#1068 T2 (Claude). Privacy/accuracy failure detected: a list row that
    counts another account's messages or cost in a scope (a mixed session, or
    one whose costs belong to another account than its messages), a scope
    missing one of the two unattributed spellings, or a cost counted twice for
    a turn that two records or two sessions hold."""
    c = _conn()
    for sid, uuid, text, ts, msg_id, req_id, account in _R_T2_MESSAGES:
        c.message(session_id=sid, uuid=uuid, source_path=f"{sid}.jsonl",
                  timestamp_utc=ts, text=text, cwd="/work/proj",
                  entry_type="assistant" if msg_id else "human",
                  model="claude-opus-4-8" if msg_id else None,
                  msg_id=msg_id, req_id=req_id, account_key=account)
    for msg_id, req_id, cost, account in _R_T2_ENTRIES:
        c.cost(source_path="acct.jsonl", model="claude-opus-4-8",
               msg_id=msg_id, req_id=req_id, inp=10, out=5, cost_usd_raw=cost,
               account_key=account)
    for scope in (_A, _B, _UNATTR):
        def ours(account):
            return (account or _UNATTR) == scope

        costs = {msg_id: cost for msg_id, _req, cost, account in _R_T2_ENTRIES
                 if ours(account)}
        expected = {}
        for sid, _uuid, _text, _ts, msg_id, _req, account in _R_T2_MESSAGES:
            if ours(account):
                count, turns = expected.get(sid, (0, frozenset()))
                expected[sid] = count + 1, turns | {msg_id} & set(costs)
        c.scoped(scope)
        got = {row["session_id"]: (row["msg_count"], row["cost_usd"])
               for row in claude_query.list_conversations(
                   c, limit=100)["conversations"]}
        assert got == {sid: (count, sum(costs[turn] for turn in turns))
                       for sid, (count, turns) in expected.items()}, scope
