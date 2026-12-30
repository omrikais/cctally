"""Claude ingest attribution (#341 Task 3 slice C, spec §1/§2).

Observe-and-stamp for the Claude entry cache: ``sync_cache`` resolves the active
Claude identity ONCE per sync from ``~/.claude.json`` (stable-read, mtime-cached)
and stamps ``account_key`` onto newly-ingested ``session_entries`` rows (and the
``session_files`` last-observed diagnostic). A torn read (mid-rewrite) DEFERS the
whole Claude tail-ingest this cycle WITHOUT advancing any per-file cursor; a
missing/api-key ``~/.claude.json`` stamps NULL (``NULL ≡ unattributed`` on the
read path — byte-stable for the no-identity test corpus).

The Claude account_observe is journaled by ``record-usage`` (not ``sync_cache``),
so ``sync_cache`` owns the cache-row stamp only — no journal double-stamp.
"""
from __future__ import annotations

import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

from conftest import as_process_owner, load_script, redirect_paths  # noqa: E402
import _lib_accounts as accts  # noqa: E402

RED_UUID = "11111111-1111-4111-8111-111111111111"
def _claude_json(uuid: str, email: str) -> str:
    return json.dumps({
        "oauthAccount": {
            "accountUuid": uuid,
            "emailAddress": email,
            "organizationUuid": "org-1",
            "plan": "max",
        },
    })


def _expected_key(uuid: str) -> str:
    return accts.account_key("claude", uuid)


def _write_session_jsonl(path: pathlib.Path, *, session_id: str, msg_id: str,
                         out_tokens: int = 100) -> None:
    """One assistant message that yields exactly one session_entries row."""
    path.parent.mkdir(parents=True, exist_ok=True)
    obj = {
        "type": "assistant",
        "sessionId": session_id,
        "cwd": "/home/u/proj",
        "timestamp": "2026-05-22T17:04:00.000Z",
        "requestId": "req-" + msg_id,
        "message": {
            "id": msg_id,
            "model": "claude-opus-4-7",
            "usage": {
                "input_tokens": 10,
                "output_tokens": out_tokens,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        },
    }
    path.write_text(json.dumps(obj) + "\n", encoding="utf-8")


def _reset_identity_cache():
    import _cctally_core as core
    core._ACTIVE_CLAUDE_ACCOUNT_CACHE.clear()
    core._ACTIVE_CLAUDE_ACCOUNT_CACHE.update({"sig": None, "identity": None})


def _stub_discovery(monkeypatch, files):
    import _cctally_cache as cc
    monkeypatch.setattr(cc, "_iter_claude_jsonl_files", lambda: list(files))


def test_identified_stamps_real_account_key(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _reset_identity_cache()
    import _cctally_core as core
    core.CLAUDE_JSON_PATH.write_text(_claude_json(RED_UUID, "red@x.com"))
    jsonl = tmp_path / "projects" / "proj" / "s1.jsonl"
    _write_session_jsonl(jsonl, session_id="sess-red", msg_id="m-red")
    _stub_discovery(monkeypatch, [jsonl])
    expected = _expected_key(RED_UUID)

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_cache"](cache)
        assert stats.files_processed == 1
        rows = cache.execute(
            "SELECT account_key FROM session_entries").fetchall()
        assert rows, "expected at least one accounting row"
        assert all(r[0] == expected for r in rows), (
            f"session_entries should stamp {expected!r}, got {rows!r}")
        frow = cache.execute(
            "SELECT account_key FROM session_files WHERE path=?",
            (str(jsonl),)).fetchone()
        assert frow[0] == expected, (
            f"session_files last-observed stamp {expected!r}, got {frow!r}")
    finally:
        cache.close()


def test_torn_claude_json_defers_without_advancing_cursor(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _reset_identity_cache()
    import _cctally_core as core
    core.CLAUDE_JSON_PATH.write_text(_claude_json(RED_UUID, "red@x.com"))
    jsonl = tmp_path / "projects" / "proj" / "s1.jsonl"
    _write_session_jsonl(jsonl, session_id="sess-red", msg_id="m-red")
    _stub_discovery(monkeypatch, [jsonl])

    real = core._resolve_active_claude_identity
    calls = {"n": 0}

    def flip():
        calls["n"] += 1
        if calls["n"] == 1:
            return {"account_key": accts.UNATTRIBUTED, "natural_id": None,
                    "email": None, "plan_type": None, "status": "torn"}
        return real()

    monkeypatch.setattr(core, "_resolve_active_claude_identity", flip)

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_cache"](cache)
        # Torn defers the whole Claude tail-ingest: nothing ingested.
        assert stats.files_deferred_torn == 1
        assert stats.files_processed == 0
        assert cache.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone() == (0,)
        # Cursor NOT advanced: no session_files row for this file.
        assert cache.execute(
            "SELECT COUNT(*) FROM session_files WHERE path=?",
            (str(jsonl),)).fetchone() == (0,)

        # Next sync (identity now stably readable) ingests the deferred file
        # and stamps the real account.
        _reset_identity_cache()
        stats2 = ns["sync_cache"](cache)
        assert stats2.files_processed == 1
        stamped = cache.execute(
            "SELECT DISTINCT account_key FROM session_entries").fetchall()
        assert stamped == [(_expected_key(RED_UUID),)], (
            f"deferred file must ingest+stamp on the next sync, got {stamped!r}")
    finally:
        cache.close()


# --------------------------------------------------------------------------
# #944 T3: journal-backed attribution glue (_cctally_claude_attribution)
# --------------------------------------------------------------------------

import pytest  # noqa: E402

LOC = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def glue(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _reset_identity_cache()
    import _cctally_claude_attribution as G
    conn = ns["open_cache_db"]()
    yield ns, G, conn
    conn.close()


def _bound_obs(name, at, *, account=True):
    import _lib_account_binding as ab
    import _lib_journal as lj
    key = accts.account_key("claude", name)
    binding = ab.capture({"status": ab.STATUS_IDENTIFIED, "account_key": key,
                          "natural_id": name, "email": None,
                          "plan_type": None})
    payload = {"weekly_percent": 1.0, "resets_at": 1, "source": "api",
               "captured_at": at, "account_binding": binding.document()}
    return lj.make_obs(at, "record-usage", "claude", payload,
                       account=key if account else None)


def _decision_op(items, *, account, basis="fallback", reason="pre_timeline"):
    import _lib_journal as lj
    return lj.make_claude_cost_account(
        basis=basis, reason=reason if basis == "fallback" else None,
        account_key=account, decided_at="2026-10-09T10:00:00.000000Z",
        journal_hw=["observations-2026-10.jsonl", 0], closing_capture=None,
        evidence=[], items=items)


def _append(*records):
    import _cctally_journal as jr
    return jr.append_records(list(records))


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_replay_is_idempotent_and_authoritative_replay_recounts(glue):
    """An incremental replay applies each journal line once; an authoritative
    one clears and rebuilds both tables from the journal, and a conflicting
    later decision is counted once either way. Detects: duplicated timeline
    evidence, or a conflict count that grows on every rebuild."""
    _ns, G, conn = glue
    a, b = accts.account_key("claude", "A"), accts.account_key("claude", "B")
    _append(_bound_obs("A", "2026-10-09T10:00:00Z"),
            _decision_op([["k1", "m1", "r1", "2026-10-09T09:00:00Z"]],
                         account=a),
            _decision_op([["k1", "m1", "r1", "2026-10-09T09:00:00Z"]],
                         account=b))
    assert G.rehydrate_claude_attribution(conn, authoritative=False)
    conn.commit()
    assert _count(conn, "claude_account_timeline") == 1
    assert G.lookup_decision(conn, G.keyed_identity("m1", "r1")).account_key == a
    assert G.decision_conflicts(conn) == 1
    assert G.rehydrate_claude_attribution(conn, authoritative=False)
    assert _count(conn, "claude_account_timeline") == 1
    assert G.decision_conflicts(conn) == 1
    assert G.rehydrate_claude_attribution(conn, authoritative=True)
    conn.commit()
    assert _count(conn, "claude_account_timeline") == 1
    assert _count(conn, "claude_cost_decisions") == 1
    assert G.decision_conflicts(conn) == 1


def test_replay_admits_only_bound_claude_usage_observations(glue):
    """An observation whose top-level stamp contradicts its binding, or one
    without a parseable capture time, is never timeline evidence. Detects:
    an unbound reading deciding an account."""
    _ns, G, conn = glue
    bad_stamp = _bound_obs("A", "2026-10-09T10:00:00Z", account=False)
    no_time = _bound_obs("A", "2026-10-09T10:00:01Z")
    no_time["payload"]["captured_at"] = "soon"
    import _lib_journal as lj
    no_time = lj.make_obs(no_time["at"], "record-usage", "claude",
                          no_time["payload"], account=no_time["account"])
    _append(bad_stamp, no_time, _bound_obs("B", "2026-10-09T10:00:02Z"))
    assert G.rehydrate_claude_attribution(conn, authoritative=True)
    rows = conn.execute(
        "SELECT captured_at_utc, account_key FROM claude_account_timeline"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("2026-10-09T10:00:02.000000Z", accts.account_key("claude", "B"))]


def test_lookup_prefers_keyed_then_physical_then_legacy(glue):
    """Detects: a record inheriting a decision of the wrong identity form, or
    an unknown-split legacy decision winning over an exact one."""
    _ns, G, conn = glue
    import _lib_claude_attribution as K
    projection = ["2026-10-09T10:00:00+00:00", "m", 1, 2, 3, 4, 1, 2, None,
                  0.5]
    unknown = projection[:6] + [None, None] + projection[8:]
    raw = b'{"x":1}'
    _append(
        _decision_op([["l1", LOC, 7, K.projection_sha256(unknown), unknown]],
                     account="u" * 32, basis="preserved_history"),
        _decision_op([["l1", LOC, 7, K.projection_sha256(projection),
                       projection]],
                     account="e" * 32, basis="preserved_history"))
    assert G.rehydrate_claude_attribution(conn, authoritative=True)
    path = "/p/s.jsonl"
    monkey_loc = K.loc_for(path)
    ident = G.record_identity(msg_id=None, req_id=None, source_path=path,
                              byte_offset=7, record_bytes=raw,
                              projection=projection)
    assert ident.form == "p1"
    # Different location: nothing.
    assert G.lookup_decision(conn, ident) is None
    ident = G.RecordIdentity(form="p1", key=K.physical_key(LOC, 7, raw),
                             loc=LOC, offset=7, digest=K.record_sha256(raw),
                             projection=projection)
    assert G.lookup_decision(conn, ident).account_key == "e" * 32
    _append(_decision_op([["p1", LOC, 7, K.record_sha256(raw), None]],
                         account="p" * 32))
    assert G.rehydrate_claude_attribution(conn, authoritative=False)
    assert G.lookup_decision(conn, ident).account_key == "p" * 32
    assert G.lookup_decision(conn, G.keyed_identity("m", "r")) is None
    assert monkey_loc != LOC


def _insert_row(conn, *, path, offset, msg_id, req_id, account, ts=None,
                out=20):
    import _cctally_cache as cc
    ts = ts or "2026-10-09T10:00:00+00:00"
    conn.execute(cc.SESSION_ENTRY_UPSERT_SQL, (
        path, offset, ts, "claude-sonnet-4-5", msg_id, req_id, 10, out, 0, 0,
        None, None, None, None, None, 1, ts, account))
    return conn.execute(
        "SELECT id FROM session_entries WHERE source_path=? AND line_offset=?",
        (path, offset)).fetchone()[0]


def _seq(conn):
    row = conn.execute("SELECT value FROM cache_meta WHERE key="
                       "'session_entries_mutation_seq'").fetchone()
    return None if row is None else int(row[0])


def test_preserve_aligns_decided_rows_and_exports_the_rest(glue):
    """A row whose identity already holds a decision takes that account (the
    mutation counter advances); every other row's current stamp is exported
    as preserved history and linked without moving the counter. Detects: a
    wipe losing a row's account, or a cache reader missing a changed row."""
    _ns, G, conn = glue
    a, b = accts.account_key("claude", "A"), accts.account_key("claude", "B")
    _append(_decision_op([["k1", "m1", "r1", None]], account=b))
    hw = G.rehydrate_claude_attribution(conn, authoritative=True)
    assert hw
    decided = _insert_row(conn, path="/p/a.jsonl", offset=0, msg_id="m1",
                          req_id="r1", account=a)
    keyed = _insert_row(conn, path="/p/a.jsonl", offset=100, msg_id="m2",
                        req_id="r2", account=a)
    unkeyed = _insert_row(conn, path="/p/a.jsonl", offset=200, msg_id=None,
                          req_id=None, account=None)
    conn.commit()
    seq0 = _seq(conn)
    result = G.preserve_unlinked_rows(conn, journal_hw=hw)
    conn.commit()
    assert (result.saved, result.aligned, result.exported,
            result.remaining) == (3, 1, 2, False)
    rows = {r[0]: tuple(r[1:]) for r in conn.execute(
        "SELECT e.id, e.account_key, d.basis, d.form FROM session_entries e"
        " JOIN claude_cost_decisions d"
        " ON d.decision_key = e.attribution_decision_key")}
    assert rows[decided] == (b, "fallback", "k1")
    assert rows[keyed] == (a, "preserved_history", "k1")
    assert rows[unkeyed] == (None, "preserved_history", "l1")
    assert _seq(conn) == (seq0 or 0) + 1
    # A second pass finds nothing unlinked and appends nothing.
    again = G.preserve_unlinked_rows(conn, journal_hw=hw)
    assert (again.saved, again.exported) == (0, 0)
    # The exported decisions survive an authoritative replay.
    assert G.rehydrate_claude_attribution(conn, authoritative=True)
    assert _count(conn, "claude_cost_decisions") == 3


# --------------------------------------------------------------------------
# #944 T4: sync_cache integration (spec 5.5-5.6; spec tests 3, 4; AC2, AC3)
# --------------------------------------------------------------------------

import datetime as _dt  # noqa: E402
import os  # noqa: E402
import time as _time  # noqa: E402
from types import SimpleNamespace  # noqa: E402

MODEL = "claude-sonnet-4-5-20250929"


@pytest.fixture
def ing(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _reset_identity_cache()
    ns["open_db"]().close()
    import _cctally_cache as cc
    import _cctally_journal as jr
    jr.ensure_account_bound_cutover()
    root = tmp_path / "projects" / "-home-u-proj"
    root.mkdir(parents=True)
    order = {"reverse": False}

    def discover():
        files = sorted(root.glob("*.jsonl"), key=str)
        return list(reversed(files)) if order["reverse"] else files
    monkeypatch.setattr(cc, "_iter_claude_jsonl_files", discover)
    return SimpleNamespace(ns=ns, root=root, mp=monkeypatch, order=order)


def _epoch(text):
    return _dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _clock(env, at):
    moment = _epoch(at)
    env.mp.setattr(_time, "time", lambda: float(moment))


def _login(name):
    import _cctally_core as core
    core.CLAUDE_JSON_PATH.write_text(json.dumps({"oauthAccount": {
        "accountUuid": name, "emailAddress": f"{name}@example.test"}}))
    _reset_identity_cache()
    return accts.account_key("claude", name)


def _line(env, at, tag, *, file="s1", out=500, newline=True, ids=True):
    obj = {"type": "assistant", "timestamp": at, "sessionId": file,
           "cwd": "/home/u/proj",
           "message": {"model": MODEL, "usage": {
               "input_tokens": 1000, "output_tokens": out,
               "cache_creation_input_tokens": 0,
               "cache_read_input_tokens": 0}}}
    if ids:
        obj["requestId"] = f"r-{tag}"
        obj["message"]["id"] = f"m-{tag}"
    with (env.root / f"{file}.jsonl").open("a") as fh:
        fh.write(json.dumps(obj) + ("\n" if newline else ""))


def _obs(name, at, **kw):
    _append(_bound_obs(name, at, **kw))


def _sync(env, **kw):
    conn = env.ns["open_cache_db"]()
    try:
        return env.ns["sync_cache"](conn, **kw)
    finally:
        conn.close()


def _rows(env):
    conn = env.ns["open_cache_db"]()
    try:
        return {r[0]: tuple(r[1:]) for r in conn.execute(
            "SELECT e.msg_id, e.account_key, d.basis, d.reason,"
            " e.output_tokens FROM session_entries e LEFT JOIN"
            " claude_cost_decisions d ON d.decision_key ="
            " e.attribution_decision_key")}
    finally:
        conn.close()


def _decision_ops(msg_id=None):
    """Every journaled claude_cost_account op (optionally naming msg_id)."""
    import _cctally_core as core
    import _lib_journal as lj
    out = []
    for seg in sorted(core.JOURNAL_DIR.glob("*.jsonl")):
        for raw in seg.read_bytes().splitlines(keepends=True):
            rec = lj.decode_line(raw)
            if not rec or rec.get("t") != "op":
                continue
            payload = rec.get("payload") or {}
            if payload.get("kind") != "claude_cost_account":
                continue
            if msg_id is None or any(
                    i[0] == "k1" and i[1] == msg_id for i in payload["items"]):
                out.append(payload)
    return out


def _journal_size():
    import _cctally_core as core
    return sum(p.stat().st_size for p in core.JOURNAL_DIR.glob("*.jsonl"))


@pytest.mark.parametrize("ingest_as,expected", [
    ("A", ("A", "timeline_agreement", None)),
])
def test_prompt_ingest_closes_with_the_capture(ing, ingest_as, expected):
    """With no observation after the record, the sync's own closing capture
    serves as Sa: agreeing with Pb it decides that account (and is journaled
    with the decision); disagreeing it falls back. Detects: a prompt ingest
    left undecided or decided without its closing evidence."""
    _obs("A", "2026-10-09T10:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    key = _login(ingest_as)
    _clock(ing, "2026-10-09T10:02:00Z")
    _sync(ing)
    account, basis, reason = expected
    assert _rows(ing)["m-x"][:3] == (accts.account_key("claude", account),
                                     basis, reason)
    (op,) = _decision_ops("m-x")
    if basis == "timeline_agreement":
        assert op["closing_capture"]["account_key"] == key
        assert op["evidence"]
    else:
        assert "closing_capture" not in op


@pytest.mark.parametrize("kind", ["legacy-writer"])
def test_excluded_and_unbound_observations_are_not_evidence(ing, kind):
    """Detects: a previous-release (excluded) or unbound reading deciding a
    record's account."""
    import _lib_journal as lj

    def bad(at):
        rec = _bound_obs("B", at)
        if kind == "legacy-writer":
            # The previous release's exact bytes: unstamped, appended past
            # the cutover chokepoint (which would otherwise stamp it).
            import _outcome_quarantine_trace as trace
            trace.raw_append([lj.unstamped_record(rec)])
            return
        payload = dict(rec["payload"])
        payload.pop("account_binding")
        _append(lj.make_obs(rec["at"], rec["src"], rec["provider"],
                            payload, account=rec["account"]))
    bad("2026-10-09T10:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    bad("2026-10-09T10:02:00Z")
    a = _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _sync(ing)
    assert _rows(ing)["m-x"][:3] == (a, "fallback", "pre_timeline")


@pytest.mark.parametrize("reverse", [False])
def test_a_resumed_copy_keeps_the_logical_decision(ing, reverse):
    """The same keyed record in two files (a resumed session) is one logical
    record with one decision, whatever the discovery order, and a later
    copy ingested under another account keeps it. Detects: a resumed copy
    re-deciding (and flipping) the account of an existing message."""
    ing.order["reverse"] = reverse
    _obs("A", "2026-10-09T10:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x", file="s1")
    _line(ing, "2026-10-09T10:01:00Z", "x", file="s2")
    _obs("A", "2026-10-09T10:02:00Z")
    _login("B")
    a = accts.account_key("claude", "A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _sync(ing)
    assert _rows(ing)["m-x"][:2] == (a, "timeline_agreement")
    assert len(_decision_ops("m-x")) == 1
    _line(ing, "2026-10-09T10:01:00Z", "x", file="s3")
    _sync(ing)
    assert _rows(ing)["m-x"][:2] == (a, "timeline_agreement")
    assert len(_decision_ops("m-x")) == 1


def test_a_streaming_upgrade_keeps_the_account_and_link(ing):
    """Compatibility: the dedup winner update raises the tokens in place and
    keeps the decided account and link (and advances the mutation counter,
    as every in-place upsert does)."""
    _obs("A", "2026-10-09T10:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x", out=100)
    _obs("A", "2026-10-09T10:02:00Z")
    a = accts.account_key("claude", "A")
    _login("B")
    _clock(ing, "2026-10-09T10:05:00Z")
    _sync(ing)
    _line(ing, "2026-10-09T10:01:00Z", "x", out=900)
    _sync(ing)
    assert _rows(ing)["m-x"] == (a, "timeline_agreement", None, 900)
    assert len(_decision_ops("m-x")) == 1


def _rewrite(env, file, records):
    """Rewrite ``file`` in place (same inode) with ``(at, tag, out)``
    records."""
    with (env.root / f"{file}.jsonl").open("r+") as fh:
        fh.truncate(0)
    for at, tag, out in records:
        _line(env, at, tag, file=file, out=out)


def _physical(env):
    """``msg_id -> (file stem, line_offset, account, link, output_tokens)``."""
    conn = env.ns["open_cache_db"]()
    try:
        return {r[0]: (pathlib.Path(r[1]).stem,) + tuple(r[2:]) for r in
                conn.execute(
                    "SELECT msg_id, source_path, line_offset, account_key,"
                    " attribution_decision_key, output_tokens"
                    " FROM session_entries")}
    finally:
        conn.close()


def test_a_rewrite_never_takes_a_key_another_file_owns(ing):
    """Detects (#1172 A5, Codex Q1): a rewrite that lands a key another file
    owns at an occupied offset displacing the occupant, or moving that key's
    ownership (its source, first account stamp or link) while its higher
    token copy must still win the usage."""
    a = _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "3", file="s1")
    _line(ing, "2026-10-09T10:01:00Z", "1", file="s2")
    _sync(ing)
    before = _physical(ing)
    assert before["m-3"][:3] == ("s1", 0, a) and before["m-3"][3]
    _login("B")
    _rewrite(ing, "s2", [("2026-10-09T10:01:00Z", "3", 900)])
    _sync(ing)
    after = _physical(ing)
    assert after == {"m-1": before["m-1"],
                     "m-3": before["m-3"][:4] + (900,)}
    assert len(_decision_ops("m-3")) == 1


def _record(at, tag, out, pad=0) -> bytes:
    """One keyed record as ``_line`` writes it, optionally padded (a
    ``uuid`` of ``pad`` bytes) so it outgrows a reader's buffer."""
    obj = {"type": "assistant", "timestamp": at, "sessionId": "s1",
           "cwd": "/home/u/proj", "requestId": f"r-{tag}",
           "message": {"id": f"m-{tag}", "model": MODEL, "usage": {
               "input_tokens": 1000, "output_tokens": out,
               "cache_creation_input_tokens": 0,
               "cache_read_input_tokens": 0}}}
    if pad:
        obj["uuid"] = "u-" + "p" * pad
    return (json.dumps(obj) + "\n").encode()


def _deferral_marker(env):
    conn = env.ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT deferred_incarnation FROM session_files").fetchone()[0]
    finally:
        conn.close()


def test_an_unread_overwrite_during_a_completing_walk_retires_nothing(ing):
    """Detects (#1193 spec 7(b), the third verification): a deferred file's
    completing walk raced by an in-place overwrite of its unread region (the
    stored key ``A`` replaced there by an equal-width ``Y`` and rewritten
    after it, beyond the bytes already read) retiring ``A`` or re-deciding
    its account from the moved file. The read must settle with nothing
    retired, and the next syncs must relocate ``A`` with its 900 tokens,
    first account and link, as the direct complete rewrite does."""
    import _cctally_cache as cc
    a = _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a", file="s1", out=900)
    _sync(ing)
    before = _physical(ing)["m-a"]
    assert before[3] is not None
    b = _login("B")
    path = ing.root / "s1.jsonl"
    x = _record("2026-10-09T10:02:00Z", "x", 500, pad=20000)
    y = _record("2026-10-09T10:03:00Z", "y", 500)
    a500 = _record("2026-10-09T10:01:00Z", "a", 500)
    assert len(y) == len(a500)
    with path.open("r+b") as fh:
        fh.write(x + a500[:-1])
    _sync(ing)
    marker = _deferral_marker(ing)
    assert marker is not None
    assert _physical(ing) == {"m-a": before}
    with path.open("r+b") as fh:
        fh.write(x + a500)
    real = cc._DigestingReader.readline
    fired = []

    def readline(self):
        line = real(self)
        if not fired and line == x:
            fired.append(True)
            with path.open("r+b") as fh:
                fh.seek(len(x))
                fh.write(y + a500)
        return line
    ing.mp.setattr(cc._DigestingReader, "readline", readline)
    stats = _sync(ing)
    ing.mp.setattr(cc._DigestingReader, "readline", real)
    assert fired
    assert _physical(ing) == {"m-a": before}
    assert _deferral_marker(ing) == marker
    assert str(path) not in stats.outstanding_paths
    assert stats.files_deferred_incomplete == 1
    _sync(ing)
    _sync(ing)
    after = _physical(ing)
    assert after["m-a"] == ("s1", len(x) + len(y), a, before[3], 900)
    assert after["m-x"][:3] == ("s1", 0, b)
    assert after["m-y"][:3] == ("s1", len(x), b)
    assert len(_decision_ops("m-a")) == 1

def test_an_unchanged_tick_does_no_attribution_work(ing):
    """Detects: a hook tick that replays, appends or writes attribution rows
    (and so moves the dashboard's mutation signal) with nothing to ingest."""
    import _cctally_claude_attribution as G
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    _sync(ing)
    size = _journal_size()
    conn = ing.ns["open_cache_db"]()
    try:
        seq = conn.execute("SELECT value FROM cache_meta WHERE key="
                           "'session_entries_mutation_seq'").fetchone()
    finally:
        conn.close()
    calls = []
    ing.mp.setattr(G, "rehydrate_claude_attribution",
                   lambda *a, **k: calls.append(1) or True)
    ing.mp.setattr(G, "append_decisions",
                   lambda *a, **k: calls.append(2) or [])
    stats = _sync(ing)
    assert stats.files_skipped_unchanged == 1 and calls == []
    assert _journal_size() == size
    conn = ing.ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT value FROM cache_meta WHERE key="
                            "'session_entries_mutation_seq'").fetchone() == seq
    finally:
        conn.close()


def _unwritable_journal(ing):
    import _cctally_journal as jr

    def boom(*_a, **_k):
        raise OSError(30, "Read-only file system")
    ing.mp.setattr(jr, "append_records", boom)


def _cli(ing, *argv):
    args = ing.ns["build_parser"]().parse_args(["cache-sync", *argv])
    return args.func(args)


def test_an_unwritable_journal_defers_a_plain_sync(ing, capsys):
    """Detects: cost rows committed with decisions that never reached the
    journal (lost on the next rebuild), or a silent CLI deferral."""
    import _cctally_claude_attribution as G
    import _cctally_journal as jr
    real = jr.append_records
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    _unwritable_journal(ing)
    capsys.readouterr()
    assert _cli(ing, "--source", "claude") == 1
    err = capsys.readouterr().err
    assert ("[cache-sync] claude sync deferred: the cctally journal could not"
            " be written. Check that the cctally journal directory is"
            " writable.") in err
    assert _rows(ing) == {}
    # The hook's path: sync_cache itself prints nothing about it and records
    # the deferral.
    stats = _sync(ing)
    assert stats.deferred_reason == "attribution_rehydration"
    assert "journal" not in capsys.readouterr().err
    conn = ing.ns["open_cache_db"]()
    try:
        assert G.deferral_recorded(conn)
    finally:
        conn.close()
    # The next sync that appends clears it.
    ing.mp.setattr(jr, "append_records", real)
    assert _sync(ing).deferred_reason is None
    conn = ing.ns["open_cache_db"]()
    try:
        assert not G.deferral_recorded(conn)
    finally:
        conn.close()
    assert set(_rows(ing)) == {"m-x"}


def test_an_unwritable_journal_defers_a_rebuild_without_wiping(ing, capsys):
    """Detects: a rebuild wiping unlinked history it could not preserve."""
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    conn = ing.ns["open_cache_db"]()
    try:
        _insert_row(conn, path=str(ing.root / "s1.jsonl"), offset=0,
                    msg_id="m-x", req_id="r-x", account="z" * 32)
        conn.execute(
            "INSERT INTO session_files (path, size_bytes, mtime_ns,"
            " last_byte_offset, last_ingested_at) VALUES (?,?,0,?,'x')",
            (str(ing.root / "s1.jsonl"),
             (ing.root / "s1.jsonl").stat().st_size,
             (ing.root / "s1.jsonl").stat().st_size))
        conn.commit()
    finally:
        conn.close()
    _login("A")
    _unwritable_journal(ing)
    capsys.readouterr()
    assert _cli(ing, "--source", "claude", "--rebuild") == 1
    err = capsys.readouterr().err
    assert ("[cache-sync] rebuild skipped (claude): the cctally journal could"
            " not be written. Check that the cctally journal directory is"
            " writable.") in err
    assert _rows(ing) == {"m-x": ("z" * 32, None, None, 20)}


def test_an_append_failure_after_the_rebuild_wipe_reports_incomplete(
        ing, capsys):
    """Detects: a rebuild that has already wiped telling the operator it was
    skipped (U5) when it in fact rebuilt every file but the deferred ones."""
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    _sync(ing)
    _line(ing, "2026-10-09T10:03:00Z", "y", file="s2")
    _clock(ing, "2026-10-09T10:06:00Z")
    _unwritable_journal(ing)
    capsys.readouterr()
    assert _cli(ing, "--source", "claude", "--rebuild") == 1
    err = capsys.readouterr().err
    assert ("[cache-sync] rebuild incomplete (claude): 1 file(s) failed"
            in err)
    assert "rebuild skipped (claude)" not in err
    assert set(_rows(ing)) == {"m-x"}


@pytest.mark.parametrize("rebuild", [False])
def test_a_torn_closing_capture_defers_like_the_first_read(ing, rebuild):
    """The closing capture is a second identity read; torn there, the whole
    sync defers before any accounting mutation, exactly as a torn first read
    does. Detects: a sync (or a rebuild's wipe) proceeding on a guessed
    closing account."""
    import _cctally_core as core
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    _sync(ing)
    _line(ing, "2026-10-09T10:03:00Z", "y")
    _clock(ing, "2026-10-09T10:06:00Z")
    conn = ing.ns["open_cache_db"]()
    try:
        cursor = conn.execute(
            "SELECT last_byte_offset FROM session_files").fetchall()
    finally:
        conn.close()
    before = _rows(ing)
    real = core._resolve_active_claude_identity
    calls = {"n": 0}

    def second_read_torn():
        calls["n"] += 1
        if calls["n"] == 2:
            return {"account_key": accts.UNATTRIBUTED, "natural_id": None,
                    "email": None, "plan_type": None, "status": "torn"}
        return real()
    ing.mp.setattr(core, "_resolve_active_claude_identity", second_read_torn)
    stats = _sync(ing, rebuild=rebuild)
    assert calls["n"] == 2
    assert stats.deferred_reason == "identity_torn"
    assert stats.files_deferred_torn == 1
    assert _rows(ing) == before
    conn = ing.ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT last_byte_offset FROM session_files").fetchall() == cursor
    finally:
        conn.close()


def _populate_two_accounts(ing):
    """A delayed-ingest fixture with independently expected accounts: two A
    records bracketed by A readings, one B record bracketed by B readings,
    ingested later under C; plus one pre-upgrade row stamped X whose record
    the walk reaches (exported as preserved history, never re-decided)."""
    _obs("A", "2026-10-09T10:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a1", out=500)
    _line(ing, "2026-10-09T10:01:30Z", "x3", out=50)
    conn = ing.ns["open_cache_db"]()
    try:
        _insert_row(conn, path=str(ing.root / "s1.jsonl"), offset=999_999,
                    msg_id="m-x3", req_id="r-x3", account="9" * 32)
        conn.commit()
    finally:
        conn.close()
    _line(ing, "2026-10-09T10:02:00Z", "a2", out=700, file="s2")
    _obs("A", "2026-10-09T10:03:00Z")
    _obs("B", "2026-10-09T11:00:00Z")
    _line(ing, "2026-10-09T11:01:00Z", "b1", out=300)
    _obs("B", "2026-10-09T11:02:00Z")
    _login("C")
    _clock(ing, "2026-10-09T12:00:00Z")
    _sync(ing)
    return {"m-a1": accts.account_key("claude", "A"),
            "m-a2": accts.account_key("claude", "A"),
            "m-b1": accts.account_key("claude", "B"),
            "m-x3": "9" * 32}


def _accounts(ing):
    return {k: v[0] for k, v in _rows(ing).items()}


@pytest.mark.parametrize("wipe", ["rebuild"])
def test_every_wipe_reproduces_the_decided_accounts(ing, wipe):
    """Detects: a wipe path restamping rows to the current login (the
    pre-#944 rebuild behaviour) or losing a decision."""
    expected = _populate_two_accounts(ing)
    assert _accounts(ing) == expected
    decisions = len(_decision_ops())
    _login("D")
    _clock(ing, "2026-10-09T13:00:00Z")
    if wipe == "rebuild":
        _sync(ing, rebuild=True)
    elif wipe == "truncation":
        # Shrinking s2 escalates to a full re-ingest; s2's record is gone.
        (ing.root / "s2.jsonl").write_text("")
        expected.pop("m-a2")
        _sync(ing)
    else:
        import _cctally_core as core
        for suffix in ("", "-wal", "-shm"):
            p = pathlib.Path(str(core.CACHE_DB_PATH) + suffix)
            if p.exists():
                p.unlink()
        _sync(ing)
    assert _accounts(ing) == expected
    assert len(_decision_ops()) == decisions


def test_an_orphans_decision_survives_until_its_transcript_returns(ing):
    """Detects: a missing transcript invalidating its decision (residual R7:
    the row returns with its decided account, not the current login)."""
    expected = _populate_two_accounts(ing)
    saved = (ing.root / "s2.jsonl").read_text()
    (ing.root / "s2.jsonl").unlink()
    _login("D")
    _sync(ing, rebuild=True)
    assert "m-a2" not in _rows(ing)
    (ing.root / "s2.jsonl").write_text(saved)
    _sync(ing)
    assert _accounts(ing) == expected


def test_a_downgrade_restamp_is_aligned_before_the_wipe(ing):
    """An older writer restamps a decided row and drops its link; the rebuild
    first aligns it back to its decision, then wipes. Detects: a
    downgrade's ingest-time restamp surviving (or blocking) a rebuild."""
    import _cctally_claude_attribution as G
    expected = _populate_two_accounts(ing)
    conn = ing.ns["open_cache_db"]()
    try:
        conn.execute("UPDATE session_entries SET account_key=?,"
                     " attribution_decision_key=NULL WHERE msg_id='m-a1'",
                     (accts.account_key("claude", "B"),))
        conn.commit()
    finally:
        conn.close()
    _sync(ing, rebuild=True)
    assert _accounts(ing) == expected
    conn = ing.ns["open_cache_db"]()
    try:
        assert G._meta_json(conn, G.ALIGNED_KEY)["count"] == 1
    finally:
        conn.close()


def test_account_scoped_reads_after_a_delayed_ingest(ing):
    """AC2: unchanged account-scoped readers return the write-time accounts'
    costs, independently expected from the transcript usage. Detects:
    per-account spend attributed to the account active at ingest."""
    _populate_two_accounts(ing)
    price = ing.ns["_calculate_entry_cost"]

    def cost(out):
        return price(MODEL, {"input_tokens": 1000, "output_tokens": out,
                             "cache_creation_input_tokens": 0,
                             "cache_read_input_tokens": 0}, request_at=None)
    start = _dt.datetime(2026, 10, 9, tzinfo=_dt.timezone.utc)
    end = start + _dt.timedelta(days=1)
    got = {}
    for name in ("A", "B", "C"):
        entries = ing.ns["get_entries"](
            start, end, skip_sync=True,
            account_key=accts.account_key("claude", name))
        got[name] = sum(price(e.model, e.usage, request_at=e.timestamp)
                        for e in entries)
    assert got["A"] == pytest.approx(cost(500) + cost(700), abs=1e-9)
    assert got["C"] == 0 and cost(50) > 0
    assert got["B"] == pytest.approx(cost(300), abs=1e-9)
    assert got["C"] == 0
    assert got["A"] > got["B"] > 0


def test_rederive_reads_the_write_time_accounts_costs(ing):
    """L1: `db rederive` re-derives per-account Claude history through its
    scratch read adapters; after a delayed ingest across an A->B switch they
    return A's and B's independently expected costs. Detects: a rederive
    re-filing A's and B's spend to the account active at ingest (C)."""
    import _cctally_rederive as R
    cctally = sys.modules["cctally"]
    _populate_two_accounts(ing)
    price = ing.ns["_calculate_entry_cost"]

    def cost(out):
        return price(MODEL, {"input_tokens": 1000, "output_tokens": out,
                             "cache_creation_input_tokens": 0,
                             "cache_read_input_tokens": 0}, request_at=None)

    def joined_cost(e):
        return price(e.model, {
            "input_tokens": e.input_tokens, "output_tokens": e.output_tokens,
            "cache_creation_input_tokens": e.cache_creation_tokens,
            "cache_read_input_tokens": e.cache_read_tokens}, request_at=None)
    start = _dt.datetime(2026, 10, 9, tzinfo=_dt.timezone.utc)
    end = start + _dt.timedelta(days=1)
    got = {}
    conn = ing.ns["open_cache_db"]()
    try:
        with R._scratch_read_adapters(conn):
            for name in ("A", "B", "C"):
                key = accts.account_key("claude", name)
                joined = cctally.get_claude_session_entries(
                    start, end, skip_sync=True, account_key=key)
                plain = cctally.get_entries(
                    start, end, skip_sync=True, account_key=key)
                got[name] = (sum(joined_cost(e) for e in joined),
                             sum(price(e.model, e.usage, request_at=e.timestamp)
                                 for e in plain))
    finally:
        conn.close()
    a, b = cost(500) + cost(700), cost(300)
    assert got["A"] == (pytest.approx(a, abs=1e-9), pytest.approx(a, abs=1e-9))
    assert got["B"] == (pytest.approx(b, abs=1e-9), pytest.approx(b, abs=1e-9))
    assert got["C"] == (0, 0)


def test_a_crash_after_the_append_recovers_without_a_second_decision(ing):
    """A process killed after its decisions reached the journal and before
    the cache commit: the next sync recovers those decisions by replay.
    Detects: a crash window producing two decisions for one record."""
    import multiprocessing
    import _cctally_cache as cc
    _obs("A", "2026-10-09T10:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "x")
    _obs("A", "2026-10-09T10:02:00Z")
    _login("B")
    _clock(ing, "2026-10-09T10:05:00Z")

    def child():
        def die(point):
            if point == "claude_precommit":
                os._exit(9)
        cc._cache_storm_test_pause = die
        _sync(ing)
        os._exit(0)
    # #787 / #861 (spec 5.1, D5): a forked child starts with no authority;
    # it stands in for a sync process, so it runs at `process`.
    proc = multiprocessing.get_context("fork").Process(
        target=as_process_owner(child))
    proc.start()
    proc.join(60)
    assert proc.exitcode == 9
    assert len(_decision_ops("m-x")) == 1
    assert _rows(ing) == {}
    _login("C")
    _sync(ing)
    assert _rows(ing)["m-x"][:2] == (accts.account_key("claude", "A"),
                                     "timeline_agreement")
    assert len(_decision_ops("m-x")) == 1


def test_an_append_failure_recovers_on_the_next_sync(ing):
    """Detects: a failed append leaving a cursor advanced past undecided
    records (they would never be ingested), or (#1042) a deferred file
    taking the earlier file of its batch down with it."""
    a = _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "w", file="s1")
    _line(ing, "2026-10-09T10:01:00Z", "x", file="s2")
    import _cctally_journal as jr
    real = jr.append_records
    calls = []

    def second_fails(records):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(30, "Read-only file system")
        return real(records)
    ing.mp.setattr(jr, "append_records", second_fails)
    stats = _sync(ing)
    assert stats.deferred_reason == "attribution_rehydration"
    assert stats.attribution_files_deferred == 1
    assert stats.files_failed == 0
    assert stats.files_processed == 1
    # s1 shared s2's batch; it commits with its cursor, s2 stays retryable.
    assert set(_rows(ing)) == {"m-w"}
    ing.mp.setattr(jr, "append_records", real)
    stats = _sync(ing)
    assert stats.deferred_reason is None
    assert _rows(ing)["m-x"][:3] == (a, "fallback", "pre_timeline")
    assert len(_decision_ops("m-w")) == 1
    assert len(_decision_ops("m-x")) == 1


# --------------------------------------------------------------------------
# #1042: the batched accounting walk (spec 6.6)
# --------------------------------------------------------------------------

def _batch_files(ing, n):
    ing.mp.setattr(sys.modules["_cctally_cache"],
                   "CLAUDE_ACCOUNTING_BATCH_FILES", n)


def _cursors(env):
    conn = env.ns["open_cache_db"]()
    try:
        return {pathlib.Path(r[0]).stem: (r[1], r[2], r[3]) for r in
                conn.execute("SELECT path, size_bytes, last_byte_offset,"
                             " session_id FROM session_files")}
    finally:
        conn.close()


def _decision_keys(env):
    conn = env.ns["open_cache_db"]()
    try:
        return {r[0] for r in conn.execute(
            "SELECT msg_id FROM claude_cost_decisions")}
    finally:
        conn.close()


def _links(env):
    conn = env.ns["open_cache_db"]()
    try:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT msg_id, attribution_decision_key FROM session_entries")}
    finally:
        conn.close()


def _mutation_seq(env):
    import _cctally_claude_attribution as G
    conn = env.ns["open_cache_db"]()
    try:
        row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                           (G.MUTATION_SEQ_KEY,)).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _committed_identities(path):
    """The files whose identity row a reader sees committed right now."""
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(path)
    try:
        return {pathlib.Path(r[0]).stem for r in conn.execute(
            "SELECT path FROM session_files WHERE session_id IS NOT NULL")}
    finally:
        conn.close()


def test_a_crash_inside_an_open_batch_commits_none_of_it(ing):
    """A process killed at the second batch's COMMIT, after both of its files
    appended their decisions. Detects (O3, O4): a batch that committed some
    of its files individually, or a resume that decides a lost batch's
    records again instead of replaying them."""
    import multiprocessing
    import _cctally_cache as cc
    a = accts.account_key("claude", "A")
    _obs("A", "2026-10-09T10:00:00Z")
    for i in range(1, 5):
        _line(ing, "2026-10-09T10:01:00Z", str(i), file=f"s{i}")
    _obs("A", "2026-10-09T10:02:00Z")
    _login("B")
    _clock(ing, "2026-10-09T10:05:00Z")
    _batch_files(ing, 2)
    seq_before = _mutation_seq(ing)

    def child():
        calls = []

        def die(point):
            if point == "claude_precommit":
                calls.append(point)
                if len(calls) == 2:
                    os._exit(9)
        cc._cache_storm_test_pause = die
        _sync(ing)
        os._exit(0)
    # #787 / #861 (spec 5.1, D5): a forked child starts with no authority;
    # it stands in for a sync process, so it runs at `process`.
    proc = multiprocessing.get_context("fork").Process(
        target=as_process_owner(child))
    proc.start()
    proc.join(60)
    assert proc.exitcode == 9
    cursors = _cursors(ing)
    assert set(cursors) == {"s1", "s2"}
    assert all(c[0] > 0 and c[0] == c[1] for c in cursors.values())
    assert set(_rows(ing)) == {"m-1", "m-2"}
    assert _decision_keys(ing) == {"m-1", "m-2"}
    assert all(_links(ing).values())
    assert _mutation_seq(ing) == seq_before + 2
    for i in range(1, 5):
        assert len(_decision_ops(f"m-{i}")) == 1
    ops_before = len(_decision_ops())
    _login("C")
    _sync(ing)
    assert len(_decision_ops()) == ops_before
    assert _rows(ing) == {
        f"m-{i}": (a, "timeline_agreement", None, 500) for i in range(1, 5)}


def test_1195_a_busy_after_an_append_refuses_and_replays_once(ing):
    """#1195 T4 (A2). s1 is released into the open batch; s2 appends its
    decision, then an exhausted cache.db wait stops its write. Detects: a
    busy isolated as s2's failure, so s1 commits and the call returns totals
    without s2; a refusal that leaves either file's rows committed; journal
    decision operations lost with the rolled-back batch; and a next sync
    that decides them again (a second journal operation, possibly another
    identity) instead of replaying them once."""
    import sqlite3 as _sqlite3
    import _cctally_cache as cc
    a = accts.account_key("claude", "A")
    _obs("A", "2026-10-09T10:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "1", file="s1")
    _line(ing, "2026-10-09T10:01:00Z", "2", file="s2")
    _obs("A", "2026-10-09T10:02:00Z")
    _login("B")
    _clock(ing, "2026-10-09T10:05:00Z")
    _batch_files(ing, 2)
    real_bump = cc._bump_mutation_seq
    bumps: list = []

    def second_file_busy(conn):
        bumps.append(1)
        if len(bumps) == 2:
            exc = _sqlite3.OperationalError("database is locked")
            exc.sqlite_errorcode = _sqlite3.SQLITE_BUSY
            exc.sqlite_errorname = "SQLITE_BUSY"
            raise exc
        return real_bump(conn)
    ing.mp.setattr(cc, "_bump_mutation_seq", second_file_busy)
    with pytest.raises(cc.ClaudeCacheBusy):
        stats = _sync(ing)
        pytest.fail(f"the busy did not refuse: {stats}")
    assert len(bumps) == 2, "the busy never reached the second file"
    # Both files rolled back; the journal holds both decisions.
    assert _rows(ing) == {}
    assert not any(c[1] for c in _cursors(ing).values()), _cursors(ing)
    journaled = {tag: _decision_ops(f"m-{tag}") for tag in ("1", "2")}
    assert all(len(ops) == 1 for ops in journaled.values()), journaled
    ops_before = _decision_ops()
    ing.mp.setattr(cc, "_bump_mutation_seq", real_bump)
    _sync(ing)
    assert _decision_ops() == ops_before
    assert {tag: _decision_ops(f"m-{tag}") for tag in ("1", "2")} == journaled
    assert _rows(ing) == {
        f"m-{i}": (a, "timeline_agreement", None, 500) for i in (1, 2)}
    assert _decision_keys(ing) == {"m-1", "m-2"}


@pytest.mark.parametrize("mode", ["lost_transaction", "restore_fails"])
def test_a_rollback_after_an_append_never_decides_again(ing, mode):
    """s3 appends its decision for m-x, then a database error rolls it back
    (its savepoint, or the whole batch). s4 repeats m-x and s1's m-a.
    Detects (O3 within one walk): a decision the journal holds but the store
    lost being decided a second time -- possibly for another account -- by
    a later file of the same walk. ``restored_then_lost``: s2's m-b is
    restored in the open batch after its savepoint rollback, and s3 then
    loses that batch; detects a restored decision that the loss discards
    again, so s4's repeat of m-b decides it a second time.
    ``restore_fails``: detects a failed restore reported as an unwritable
    journal (the journal was written), or a walk that goes on attributing
    after it."""
    import sqlite3 as _sqlite3
    import _cctally_cache as cc
    import _cctally_claude_attribution as G
    a = _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a", file="s1")
    _line(ing, "2026-10-09T10:01:00Z", "b", file="s2")
    _line(ing, "2026-10-09T10:01:00Z", "x", file="s3")
    _line(ing, "2026-10-09T10:01:00Z", "a", file="s4")
    _line(ing, "2026-10-09T10:01:00Z", "x", file="s4")
    if mode == "restored_then_lost":
        _line(ing, "2026-10-09T10:01:00Z", "b", file="s4")
    real_bump = cc._bump_mutation_seq
    bumps = []

    def third_file_fails(conn):
        bumps.append(1)
        if len(bumps) == 2 and mode == "restored_then_lost":
            raise _sqlite3.OperationalError("simulated failure after append")
        if len(bumps) == 3:
            if mode in ("lost_transaction", "restored_then_lost"):
                conn.rollback()
            raise _sqlite3.OperationalError("simulated failure after append")
        return real_bump(conn)
    ing.mp.setattr(cc, "_bump_mutation_seq", third_file_fails)
    if mode == "restore_fails":
        real_restore = G.restore_decision_ops

        def boom(*_a, **_k):
            raise _sqlite3.OperationalError("simulated restore failure")
        ing.mp.setattr(G, "restore_decision_ops", boom)
    stats = _sync(ing)
    for tag in ("a", "b", "x"):
        assert len(_decision_ops(f"m-{tag}")) == 1, tag
    assert "s3" not in _cursors(ing)
    if mode == "savepoint":
        assert stats.files_failed == 1
        assert set(_cursors(ing)) == {"s1", "s2", "s4"}
        assert set(_rows(ing)) == {"m-a", "m-b", "m-x"}
    elif mode == "lost_transaction":
        assert stats.files_failed == 3
        assert set(_cursors(ing)) == {"s4"}
    elif mode == "restored_then_lost":
        # s2 failed, then s3's loss failed s1 with it; s4 committed alone.
        assert stats.files_failed == 3
        assert set(_cursors(ing)) == {"s4"}
        assert set(_rows(ing)) == {"m-a", "m-b", "m-x"}
    else:
        # The restore failed: the walk stops as a failed walk after
        # committing the files released before it. No attribution deferral:
        # the journal was written, and the next sync replays it.
        assert stats.deferred_reason is None
        assert stats.files_failed == 1
        assert not stats.full_walk_complete
        assert set(_cursors(ing)) == {"s1", "s2"}
        assert set(_rows(ing)) == {"m-a", "m-b"}
        conn = ing.ns["open_cache_db"]()
        try:
            assert not G.deferral_recorded(conn)
        finally:
            conn.close()
    ing.mp.setattr(cc, "_bump_mutation_seq", real_bump)
    if mode == "restore_fails":
        ing.mp.setattr(G, "restore_decision_ops", real_restore)
    _sync(ing)
    assert set(_cursors(ing)) == {"s1", "s2", "s3", "s4"}
    rows = _rows(ing)
    assert set(rows) == {"m-a", "m-b", "m-x"}
    assert {r[0] for r in rows.values()} == {a}
    for tag in ("a", "b", "x"):
        assert len(_decision_ops(f"m-{tag}")) == 1, tag


def _precommit_probe(ing):
    """Record, at each batch's ``claude_precommit`` seam, the identity rows
    a reader sees committed. Successive differences are the batches."""
    import _cctally_cache as cc
    import _cctally_core as core
    seen = []

    def probe(point):
        if point == "claude_precommit":
            seen.append(_committed_identities(core.CACHE_DB_PATH))
    ing.mp.setattr(cc, "_cache_storm_test_pause", probe)
    return seen


def _batches(seen):
    import _cctally_core as core
    snapshots = seen + [_committed_identities(core.CACHE_DB_PATH)]
    return [after - before for before, after in zip(snapshots, snapshots[1:])]


@pytest.mark.parametrize("rebuild", [True])
def test_a_failed_restore_during_a_rebuild_reports_incomplete(
        ing, capsys, rebuild):
    """A sync in which a file fails after its append and the restore of its
    decisions then fails, so the walk stops as a failed walk. Detects: a
    rebuild that already wiped the store reporting itself skipped, or any
    sync reporting that the journal could not be written when it was."""
    import sqlite3 as _sqlite3
    import _cctally_cache as cc
    import _cctally_claude_attribution as G
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a", file="s1")
    _line(ing, "2026-10-09T10:01:00Z", "x", file="s2")
    real_attr = cc._attribute_claude_rows

    def fails_after_append(conn, run, path_str, rows, metas):
        out = real_attr(conn, run, path_str, rows, metas)
        if pathlib.Path(path_str).name == "s2.jsonl":
            raise _sqlite3.OperationalError("simulated failure after append")
        return out
    ing.mp.setattr(cc, "_attribute_claude_rows", fails_after_append)

    def boom(*_a, **_k):
        raise _sqlite3.OperationalError("simulated restore failure")
    ing.mp.setattr(G, "restore_decision_ops", boom)
    capsys.readouterr()
    if rebuild:
        assert _cli(ing, "--source", "claude", "--rebuild") == 1
    else:
        _cli(ing, "--source", "claude")
    err = capsys.readouterr().err
    if rebuild:
        assert ("[cache-sync] rebuild incomplete (claude): 1 file(s) failed"
                in err)
        assert "rebuild skipped (claude)" not in err
    assert "journal could not be written" not in err
    assert cc.CLAUDE_ATTRIBUTION_SYNC_DEFERRED_MESSAGE not in err
    assert cc.CLAUDE_ATTRIBUTION_REBUILD_DEFERRED_MESSAGE not in err


@pytest.mark.parametrize("case", ["oversized"])
def test_batch_bounds_admit_before_exceeding(ing, case):
    """Detects (O8): a batch bound checked only after a file joined, so the
    batch overshoots it; an oversized file sharing a batch; and a walk of
    identity-only backfills that is never bounded."""
    import _cctally_cache as cc
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    tags = {"s1": 1, "s2": 3 if case == "oversized" else 1, "s3": 1}
    for name, count in tags.items():
        for j in range(count):
            _line(ing, "2026-10-09T10:01:00Z", f"{name}-{j}", file=name)
    size = {name: (ing.root / f"{name}.jsonl").stat().st_size
            for name in tags}
    if case == "oversized":
        ing.mp.setattr(cc, "CLAUDE_ACCOUNTING_BATCH_BYTES", size["s1"] + 1)
        expected = [{"s1"}, {"s2"}, {"s3"}]
    elif case == "exceeds":
        ing.mp.setattr(cc, "CLAUDE_ACCOUNTING_BATCH_BYTES",
                       size["s1"] + size["s2"] + size["s3"] // 2)
        expected = [{"s1", "s2"}, {"s3"}]
    else:
        _sync(ing)
        conn = ing.ns["open_cache_db"]()
        try:
            conn.execute("UPDATE session_files SET session_id = NULL,"
                         " project_path = NULL")
            conn.commit()
        finally:
            conn.close()
        _batch_files(ing, 2)
        expected = [{"s1", "s2"}, {"s3"}]
    seen = _precommit_probe(ing)
    stats = _sync(ing)
    assert stats.files_failed == 0
    assert _batches(seen) == expected


def test_the_neighbour_memo_holds_only_the_current_file(ing):
    """The sync's timeline-neighbour memo is scoped to the file being
    attributed. Detects: a memo that kept every interval of the whole run --
    a cold first sync of a 697,733-row store peaked at 1,188 MB RSS against
    630 MB before write-time attribution."""
    import _cctally_cache as cc
    _login("A")
    _clock(ing, "2026-10-09T12:00:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a", file="s1")
    _line(ing, "2026-10-09T10:02:00Z", "b", file="s2")
    real = cc._attribute_claude_rows
    seen = []

    def spy(conn, run, path_str, rows, metas):
        out = real(conn, run, path_str, rows, metas)
        seen.append((pathlib.Path(path_str).name, set(run.memo)))
        return out
    ing.mp.setattr(cc, "_attribute_claude_rows", spy)
    _sync(ing)
    assert [name for name, _keys in seen] == ["s1.jsonl", "s2.jsonl"]
    first, second = seen[0][1], seen[1][1]
    assert first and second
    assert not first & second


@pytest.mark.parametrize("bad,stored_msg_id", [
    ({"requestId": ""}, "m-bad"),
], ids=["empty-requestId"])
def test_an_invalid_record_id_never_wedges_ingest(ing, bad, stored_msg_id):
    """#944 F1: one transcript line with an empty requestId (or a numeric
    message.id) aborted every later sync: its ids reached the journal as a
    keyed item the validator rejects, a ValueError no sync path catches.
    Such a record is identified by its bytes (physical form), the walk goes
    on to the next files, and later syncs keep ingesting. Also pins #944 F7:
    the walk keeps raw line bytes only for records it identifies by bytes."""
    import _cctally_cache as cc
    _obs("A", "2026-10-09T10:00:00Z")
    obj = {"type": "assistant", "timestamp": "2026-10-09T10:01:00Z",
           "sessionId": "s1", "cwd": "/home/u/proj", "requestId": "r-bad",
           "message": {"id": "m-bad", "model": MODEL, "usage": {
               "input_tokens": 1000, "output_tokens": 500,
               "cache_creation_input_tokens": 0,
               "cache_read_input_tokens": 0}}}
    for key, value in bad.items():
        if isinstance(value, dict):
            obj[key].update(value)
        else:
            obj[key] = value
    with (ing.root / "s1.jsonl").open("a") as fh:
        fh.write(json.dumps(obj) + "\n")
    _line(ing, "2026-10-09T10:01:30Z", "ok", file="s1")
    _line(ing, "2026-10-09T10:02:00Z", "next", file="s2")
    _obs("A", "2026-10-09T10:03:00Z")
    a = accts.account_key("claude", "A")
    _login("B")
    _clock(ing, "2026-10-09T10:05:00Z")
    real = cc._attribute_claude_rows
    kept = []

    def spy(conn, run, path_str, rows, metas):
        kept.extend((r[4] is not None and r[5] is not None, raw is not None)
                    for r, (raw, _ts) in zip(rows, metas))
        return real(conn, run, path_str, rows, metas)
    ing.mp.setattr(cc, "_attribute_claude_rows", spy)
    _sync(ing)
    rows = _rows(ing)
    assert {k: v[:2] for k, v in rows.items()} == {
        "m-ok": (a, "timeline_agreement"),
        "m-next": (a, "timeline_agreement"),
        stored_msg_id: (a, "timeline_agreement")}
    assert sorted(kept) == [(False, True), (True, False), (True, False)]
    forms = [i[0] for op in _decision_ops() for i in op["items"]]
    assert sorted(forms) == ["k1", "k1", "p1"]
    # Every later sync still ingests.
    _line(ing, "2026-10-09T10:02:30Z", "later", file="s2")
    _sync(ing)
    assert _rows(ing)["m-later"][:2] == (a, "timeline_agreement")


# --------------------------------------------------------------------------
# #1257: a replay never keeps other commands out of cache.db for long
# --------------------------------------------------------------------------

import collections  # noqa: E402
import sqlite3  # noqa: E402

#: The limits of a refill, small enough that a dozen rows need several batches.
SMALL_LIMITS = (2, 3)
STAGING = ("claude_cost_decisions_refill", "claude_account_timeline_refill")
_DECIDED_AT = 11  # the column of a `claude_cost_decisions` row


def _limits(monkeypatch, direct, fill):
    import _cctally_claude_attribution as G
    monkeypatch.setattr(G, "_DIRECT_ROWS", direct, raising=False)
    monkeypatch.setattr(G, "_FILL_ROWS", fill, raising=False)


def _op_at(at, items, *, account, basis="fallback"):
    import _lib_journal as lj
    return lj.make_claude_cost_account(
        basis=basis, reason="pre_timeline" if basis == "fallback" else None,
        account_key=account, decided_at=f"2026-10-09T{at}:00.000000Z",
        journal_hw=["observations-2026-10.jsonl", 0], closing_capture=None,
        evidence=[], items=items)


def _k1(*tags, ts="2026-10-09T09:00:00Z"):
    return [["k1", f"m{tag}", f"r{tag}", ts] for tag in tags]


def _append_in(month, *records):
    import _cctally_journal as jr
    return jr.append_records(list(records), now_utc=_dt.datetime(
        2026, month, 9, tzinfo=_dt.timezone.utc))


def _replay_journal():
    """A journal of two segments with everything first-wins has to settle: a
    key twice in one op, duplicates and conflicts within and across ops and
    segments, a NULL account, every identity form, and two observations at
    one captured time. Returns its three coordinates: before the first
    conflict outside the first segment, after the last conflict, the end."""
    import _lib_claude_attribution as K
    a, b = accts.account_key("claude", "A"), accts.account_key("claude", "B")
    projection = ["2026-10-09T10:00:00+00:00", "m", 1, 2, 3, 4, 1, 2, None,
                  0.5]
    first = _append_in(
        10, _bound_obs("A", "2026-10-09T10:00:00Z"),
        _op_at("10:10", [*_k1(1), *_k1(1, ts=None), *_k1(2)], account=a),
        _op_at("10:20", _k1(1, 3), account=b),
        _bound_obs("B", "2026-10-09T10:00:00Z"),
        _op_at("11:05", _k1(7), account=None))
    second = _append_in(
        11, _op_at("11:30", _k1(2, 4), account=a),
        _op_at("11:31", [["p1", LOC, 7, "d" * 64, None]], account=b),
        _op_at("11:32", [["l1", LOC, 9, K.projection_sha256(projection),
                          projection]], account=a, basis="preserved_history"),
        _bound_obs("B", "2026-10-09T11:45:00Z"),
        _op_at("12:00", _k1(3), account=a),
        _op_at("12:10", _k1(5, 6, 8), account=a))
    return first, second, _append_in(
        11, _bound_obs("A", "2026-10-09T12:30:00Z"),
        _op_at("12:40", _k1(9, 10, 11), account=b))


def _journal_rows():
    """``(table, position, decided_at, rows)`` of every op and observation of
    the journal, in order, built without the code under test."""
    import _cctally_core as core
    import _lib_claude_attribution as K
    import _lib_journal as lj

    def decision(item, payload, where):
        form, ids, loc, at, digest, ts, projection = (
            item[0], (None, None), None, None, None, None, None)
        if form == "k1":
            ids, ts = (item[1], item[2]), (item[3] if len(item) > 3 else None)
            key = K.keyed_key(*ids)
        elif form == "p1":
            loc, at, digest, ts = item[1:]
            key = K.physical_key_from_digest(loc, at, digest)
        else:
            loc, at, digest, projection = item[1:]
            key = K.legacy_key_from_digest(loc, at, digest)
            projection = K.projection_json(projection)
        return (key, form, *ids, loc, at, digest, payload.get("account_key"),
                payload["basis"], payload.get("reason"), payload["rule"],
                payload["decided_at"], ts, projection, *where)
    out = []
    for path in sorted(core.JOURNAL_DIR.glob("*.jsonl")):
        offset = 0
        for raw in path.read_bytes().splitlines(keepends=True):
            rec, where = lj.decode_line(raw), (path.name, offset)
            offset += len(raw)
            payload = rec.get("payload") or {}
            if payload.get("kind") == "claude_cost_account":
                out.append(("decisions", where, payload["decided_at"], [
                    decision(item, payload, where)
                    for item in payload["items"]]))
            elif rec.get("src") == "record-usage":
                captured = payload["captured_at"].replace("Z", ".000000Z")
                out.append(("timeline", where, None, [
                    (captured, 1_000_000, rec.get("account"), *where)]))
    return out


def _state(conn, schema="main"):
    """Everything a replay may change, read in one transaction."""
    import _cctally_db as db
    conn.execute("BEGIN")
    try:
        meta = dict(conn.execute(
            f"SELECT key, value FROM {schema}.cache_meta WHERE key IN (?,?,?)",
            ("claude_attribution_rehydrated_hw",
             "claude_cost_decision_conflicts",
             db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY)).fetchall())
        return {
            "decisions": {row[0]: tuple(row) for row in conn.execute(
                f"SELECT * FROM {schema}.claude_cost_decisions")},
            "timeline": sorted((tuple(row) for row in conn.execute(
                f"SELECT * FROM {schema}.claude_account_timeline")),
                key=repr),
            "cursor": json.loads(meta.get(
                "claude_attribution_rehydrated_hw", "null")),
            "conflicts": json.loads(meta.get(
                "claude_cost_decision_conflicts", "null")),
            # A store may lack the table.
            "revisions": dict(conn.execute(
                "SELECT bucket, revision FROM"
                f" {schema}.claude_attribution_revisions").fetchall()
                if conn.execute(
                    f"SELECT 1 FROM {schema}.sqlite_master"
                    " WHERE name='claude_attribution_revisions'").fetchone()
                else ()),
            "generation": meta.get(
                db.CLAUDE_ATTRIBUTION_REVISION_GENERATION_KEY),
        }
    finally:
        conn.rollback()


def _put(conn, start):
    """Make the two tables, the cursor and the conflicts exactly ``start``."""
    conn.execute("DELETE FROM claude_cost_decisions")
    conn.execute("DELETE FROM claude_account_timeline")
    conn.executemany("INSERT INTO claude_cost_decisions VALUES ("
                     + ",".join("?" * 16) + ")", start["decisions"].values())
    conn.executemany("INSERT INTO claude_account_timeline VALUES (?,?,?,?,?)",
                     start["timeline"])
    for key, doc in (("claude_attribution_rehydrated_hw", start["cursor"]),
                     ("claude_cost_decision_conflicts", start["conflicts"])):
        conn.execute("DELETE FROM cache_meta WHERE key=?", (key,))
        if doc is not None:
            conn.execute("INSERT INTO cache_meta VALUES (?, ?)",
                         (key, json.dumps(doc)))
    conn.commit()


def _cursor_at(position):
    import _cctally_claude_attribution as G
    import _cctally_journal as jr
    import _lib_claude_attribution as K
    return {"segment": position[0], "offset": position[1],
            "rule": K.RULE_VERSION, "admission": G._admission_fingerprint(
                jr.find_account_bound_cutover())}


NOTHING = {"decisions": {}, "timeline": [], "cursor": None,
           "conflicts": None, "revisions": {}, "generation": "1"}


def _expected(start, *, authoritative, end, through=None):
    """The rule itself, one row at a time: the first decision of a key wins,
    a later one for another account is a conflict, and every row deleted or
    inserted counts once for the hour it was decided in."""
    decisions = {} if authoritative else dict(start["decisions"])
    timeline = [] if authoritative else list(start["timeline"])
    revisions = collections.Counter(start["revisions"])
    if authoritative:
        revisions.update(
            row[_DECIDED_AT][:13] for row in start["decisions"].values())
    conflicts, last_at = 0, None
    known = {(row[0], *row[3:]) for row in timeline}
    cursor = None if authoritative else (
        start["cursor"]["segment"], start["cursor"]["offset"])
    segments = {where[0] for _t, where, _at, _rows in _journal_rows()}
    for table, where, decided_at, rows in _journal_rows():
        if through is not None and where >= through or (
                cursor is not None and cursor[0] in segments
                and where < cursor):
            continue
        for row in rows:
            if table == "timeline":
                if (row[0], *row[3:]) not in known:
                    timeline.append(row)
            elif row[0] not in decisions:
                decisions[row[0]] = row
                revisions[row[_DECIDED_AT][:13]] += 1
            elif decisions[row[0]][7] != row[7]:
                conflicts, last_at = conflicts + 1, decided_at
    if authoritative:
        document = {"count": conflicts, "last_at": last_at}
    elif conflicts:
        document = {"count": (start["conflicts"] or {"count": 0})["count"]
                    + conflicts, "last_at": last_at}
    else:
        document = start["conflicts"]
    return {"decisions": decisions, "timeline": sorted(timeline, key=repr),
            "cursor": _cursor_at(end), "conflicts": document,
            "revisions": dict(revisions), "generation": start["generation"]}


def _changed(state, *, drop=(), rows=(), observations=None, **fields):
    """``state`` without the keys of ``drop`` and with ``rows`` in place."""
    decisions = {key: row for key, row in state["decisions"].items()
                 if key not in drop}
    decisions.update({row[0]: row for row in rows})
    timeline = state["timeline"] if observations is None else observations
    return {**state, "decisions": decisions, "timeline": timeline, **fields}


def _key(tag):
    import _lib_claude_attribution as K
    return K.keyed_key(f"m{tag}", f"r{tag}")


def _with(row, **columns):
    names = ("decision_key", "form", "msg_id", "req_id", "loc", "byte_offset",
             "digest", "account_key", "basis", "reason", "rule",
             "decided_at_utc", "record_ts_utc", "projection_json",
             "journal_segment", "journal_offset")
    return tuple(columns.get(name, value) for name, value in zip(names, row))


def _authoritative_starts(end):
    """Start states whose result is the journal and nothing else."""
    healthy = _expected(NOTHING, authoritative=True, end=end)
    rows, seen = healthy["decisions"], healthy["timeline"]
    later = [row for _t, _w, _at, items in _journal_rows() for row in items
             if row[0] == _key(1)][-1]
    assert later[7] != rows[_key(1)][7]
    stale = {"count": 99, "last_at": "2020-01-01T00:00:00.000000Z"}
    moved = _with(rows[_key(2)], account_key="x" * 32)
    return {
        "healthy": healthy,
        "rows missing": _changed(
            healthy, drop=(_key(1), _key(4), _key(9)),
            observations=seen[1:], conflicts=stale),
        "empty": dict(NOTHING),
        "an extra row": _changed(healthy, rows=[
            _with(rows[_key(2)], decision_key=_key("X"), msg_id="mX")]),
        "a wrong row": _changed(healthy, rows=[moved], conflicts=stale),
        "a row later than the first decision": _changed(
            healthy, rows=[later]),
        "a row of an unknown segment": _changed(healthy, rows=[
            _with(rows[_key(2)],
                  journal_segment="observations-2001-01.jsonl")]),
        "a doubled observation": _changed(
            healthy, observations=[*seen, seen[0]]),
        "a wrong observation": _changed(healthy, observations=[
            (*seen[0][:2], "x" * 32, *seen[0][3:]), *seen[1:]]),
        "no cursor": _changed(healthy, rows=[moved], cursor=None),
        "a cursor of another rule version": _changed(
            healthy, rows=[moved], cursor={**healthy["cursor"], "rule": 0}),
    }


def _incremental_starts(first, second, end):
    """Start states with a valid cursor: every live row stays."""
    old = _expected(NOTHING, authoritative=True, end=first,
                    through=(first[0], first[1]))
    quiet = _expected(NOTHING, authoritative=True, end=second,
                      through=(second[0], second[1]))
    full = _expected(NOTHING, authoritative=True, end=end)
    late = [full["decisions"][_key(tag)] for tag in (5, 6, 8)]
    return {
        "an older cursor": old,
        "damaged rows before the cursor": _changed(
            old, drop=(_key(2),), rows=[
                _with(old["decisions"][_key(3)], account_key="x" * 32)]),
        "rows appended past the cursor": _changed(
            old, rows=late, observations=[
                *old["timeline"], *(row for row in full["timeline"]
                                    if "T11:45" in row[0])]),
        "a suffix without a conflict": quiet,
        "a cursor whose segment is gone": _changed(old, cursor=_cursor_at(
            ("observations-2001-01.jsonl", 5))),
        "nothing new": _changed(old, cursor=_cursor_at(end)),
    }


def _replay(conn, *, authoritative):
    import _cctally_claude_attribution as G
    hw = G.rehydrate_claude_attribution(conn, authoritative=authoritative)
    conn.commit()
    return hw


def _leftovers(conn):
    return [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN (?, ?)", STAGING)]


@pytest.mark.parametrize("limits", [None, SMALL_LIMITS],
                         ids=["within the limits", "over the limits"])
def test_a_replay_keeps_the_first_decision_from_every_start(
        glue, monkeypatch, limits):
    """Detects: costs that move to another account after a rebuild, an
    interrupted upgrade or a long pause, because the replay kept a wrong row,
    lost one, took a later decision or repaired what an incremental replay
    must leave alone; and a doctor line reused although its decisions
    changed (the revisions)."""
    _ns, _G, conn = glue
    if limits:
        _limits(monkeypatch, *limits)
    first, second, end = _replay_journal()
    starts = [(name, True, start)
              for name, start in _authoritative_starts(end).items()]
    starts += [(name, False, start) for name, start in
               _incremental_starts(first, second, end).items()]
    for name, authoritative, start in starts:
        _put(conn, start)
        before = _state(conn)
        # Without a usable cursor an ordinary sync is authoritative too.
        hw = _replay(conn, authoritative=authoritative and
                     "cursor" not in name)
        after = _state(conn)
        want = _expected(before, authoritative=authoritative, end=end)
        assert hw == end, name
        for part in want:
            assert after[part] == want[part], (name, part)
        assert _leftovers(conn) == [], name


@pytest.mark.parametrize("absent", ["insert", "delete", "table"])
@pytest.mark.parametrize("limits", [None, SMALL_LIMITS],
                         ids=["within the limits", "over the limits"])
def test_a_replay_counts_revisions_only_where_the_store_does(
        glue, monkeypatch, limits, absent):
    """Detects: `cache-sync --rebuild` that fails for good with `no such
    table` on a store whose revision table was never made, and a doctor line
    reused or recomputed for no reason because a replay counted what the
    store's own triggers do not."""
    _ns, _G, conn = glue
    if limits:
        _limits(monkeypatch, *limits)
    first, second, end = _replay_journal()
    table = "claude_attribution_revisions"
    named = {"insert": "trg_claude_attr_rev_decision_ins",
             "delete": "trg_claude_attr_rev_decision_del"}.get(absent)
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
            " AND instr(sql, ?)", (table,)).fetchall():
        if named in (None, name):
            conn.execute(f"DROP TRIGGER {name}")
    if named is None:
        conn.execute(f"DROP TABLE {table}")
    healthy = _expected(NOTHING, authoritative=True, end=end)

    def hours(rows, counted):
        return collections.Counter(
            row[_DECIDED_AT][:13] for row in rows if counted)
    for authoritative, start in (
            (True, _changed(healthy, drop=(_key(1), _key(4)))),
            (True, _swapped_accounts(healthy)),
            (True, dict(NOTHING)),
            (False, _incremental_starts(first, second, end)[
                "an older cursor"])):
        _put(conn, start)
        before = _state(conn)
        assert _replay(conn, authoritative=authoritative) == end
        after = _state(conn)
        want = _expected(before, authoritative=authoritative, end=end)
        assert after["decisions"] == want["decisions"]
        old, new = before["decisions"], after["decisions"]
        counted = collections.Counter(before["revisions"])
        counted.update(hours(old.values(), authoritative
                             and absent == "insert"))
        counted.update(hours(
            (row for key, row in new.items()
             if authoritative or key not in old), absent == "delete"))
        assert after["revisions"] == dict(counted)
        assert _leftovers(conn) == []


class _Watched(sqlite3.Connection):
    """A store connection that reports each commit of a transaction and can
    refuse a statement."""

    on_commit = None
    refused = None
    commits = 0

    def commit(self):
        if self.on_commit is None or not self.in_transaction:
            return super().commit()
        self.commits += 1
        number = self.commits
        self.on_commit("before", number)
        super().commit()
        self.on_commit("after", number)

    def execute(self, sql, *args):
        if self.refused is not None and sql.startswith(self.refused):
            raise sqlite3.OperationalError(f"refused: {sql}")
        return super().execute(sql, *args)


def _watched(timeout=5.0):
    import _cctally_core as core
    return sqlite3.connect(str(core.CACHE_DB_PATH), factory=_Watched,
                           timeout=timeout)


def _swapped_accounts(state):
    """As many rows as ``state``, every one with another account."""
    a, b = accts.account_key("claude", "A"), accts.account_key("claude", "B")
    other = {a: b, b: a, None: a}
    return _changed(
        state, rows=[_with(row, account_key=other[row[7]])
                     for row in state["decisions"].values()],
        observations=[(*row[:2], other[row[2]], *row[3:])
                      for row in state["timeline"]],
        conflicts={"count": 7, "last_at": "2020-01-01T00:00:00.000000Z"})


def _refill_start(kind, first, second, end):
    """A start state that needs a refill: a live table with the wrong
    accounts, or a cursor far behind the journal."""
    if kind == "authoritative":
        return _swapped_accounts(
            _expected(NOTHING, authoritative=True, end=first))
    return _incremental_starts(first, second, end)["an older cursor"]


REFILLS = ["authoritative", "suffix"]


@pytest.mark.parametrize("kind", REFILLS)
def test_a_reader_never_sees_half_a_replay(glue, monkeypatch, kind):
    """Detects: a conversation message filed for good under the wrong
    account, because its ingest read the tables while a replay was filling
    them (an observation already there, the decision that contradicts it
    not yet)."""
    import _cctally_core as core
    _ns, _G, conn = glue
    _limits(monkeypatch, *SMALL_LIMITS)
    first, second, end = _replay_journal()
    _put(conn, _refill_start(kind, first, second, end))
    direct = sqlite3.connect(str(core.CACHE_DB_PATH))
    attached = sqlite3.connect(":memory:")
    attached.execute("ATTACH DATABASE ? AS cache_db",
                     (str(core.CACHE_DB_PATH),))
    readers = ((direct, "main"), (attached, "cache_db"))
    writer, seen = _watched(), []
    try:
        old = [_state(*reader) for reader in readers]
        assert old[0] == old[1]

        def look(when, _number):
            if when == "after":
                states = [_state(*reader) for reader in readers]
                assert states[0] == states[1]
                seen.append(states[0])
        writer.on_commit = look
        assert _replay(writer, authoritative=kind == "authoritative") == end
        new = _state(direct)
        assert new == _expected(
            old[0], authoritative=kind == "authoritative", end=end)
        assert all(state in (old[0], new) for state in seen)
        published = seen.index(new)
        assert published >= 2, "the replay was not written in batches"
        assert seen[published:] == [new] * (len(seen) - published)
    finally:
        for handle in (writer, direct, attached):
            handle.close()


class _Killed(BaseException):
    """The process ends here."""


@pytest.mark.parametrize("kind", REFILLS)
def test_a_replay_killed_at_any_commit_is_finished_by_the_next(
        glue, monkeypatch, kind):
    """Detects: decisions lost, counted twice or left half written when the
    machine goes down or the user stops a rebuild in the middle of a
    replay."""
    _ns, _G, conn = glue
    _limits(monkeypatch, *SMALL_LIMITS)
    first, second, end = _replay_journal()
    start = _refill_start(kind, first, second, end)
    authoritative = kind == "authoritative"
    stops, number, finished = [], 1, False
    while not finished:
        for when in ("before", "after"):
            _put(conn, start)
            old = _state(conn)
            want = _expected(old, authoritative=authoritative, end=end)
            writer = _watched()

            def stop(at, count):
                if (at, count) == (when, number):
                    raise _Killed()
            writer.on_commit = stop
            try:
                _replay(writer, authoritative=authoritative)
                finished = True
            except _Killed:
                pass
            finally:
                writer.close()
            left = _state(conn)
            if finished:
                break
            stops.append(left == want)
            if left != want:
                assert left == old, (when, number)
                assert _replay(conn, authoritative=authoritative) == end
                assert _state(conn) == want, (when, number)
                assert _leftovers(conn) == [], (when, number)
        number += 1
    assert stops.count(True) == 1 and stops[-1], (
        "one commit publishes the rows, and it is the last one")
    assert len(stops) > 6, "the replay was not written in batches"


def _schema(conn, *tables):
    """The structure of ``tables``, whatever way their CREATE is spelled."""
    marks = ",".join("?" * len(tables))
    return {
        "columns": {table: conn.execute(
            f"SELECT * FROM pragma_table_xinfo('{table}')").fetchall()
            for table in tables},
        "indexes": {table: sorted(row[1:] for row in conn.execute(
            f"SELECT * FROM pragma_index_list('{table}')"))
            for table in tables},
        "objects": conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE type"
            f" IN ('index', 'trigger') AND tbl_name IN ({marks})"
            " ORDER BY type, name", tables).fetchall(),
    }


ATTRIBUTION_TABLES = ("claude_cost_decisions", "claude_account_timeline")


@pytest.mark.parametrize("fault", ["inside the swap", "a competing writer"])
def test_a_failed_refill_leaves_nothing_open_or_changed(
        glue, monkeypatch, fault):
    """Detects: a failed replay whose half-done transaction the surrounding
    sync commits, a store that loses its triggers with it, and a refill that
    waits again and again for another command instead of giving way."""
    import _cctally_db as db
    import _cctally_core as core
    _ns, _G, conn = glue
    _limits(monkeypatch, *SMALL_LIMITS)
    first, second, end = _replay_journal()
    _put(conn, _refill_start("authoritative", first, second, end))
    old = _state(conn)
    schema = _schema(conn, *ATTRIBUTION_TABLES, "session_entries")
    writer, rival = _watched(timeout=0), sqlite3.connect(
        str(core.CACHE_DB_PATH), isolation_level=None)
    writer.execute("PRAGMA secure_delete=1").fetchall()

    def settings():
        return [writer.execute(f"PRAGMA {name}").fetchone()[0] for name in (
            "secure_delete", "legacy_alter_table", "busy_timeout")]
    before = settings()
    refilling = []

    def compete(when, _number):
        if when == "after" and not rival.in_transaction and _leftovers(conn):
            refilling.append(True)
            rival.execute("BEGIN IMMEDIATE")
    try:
        if fault == "inside the swap":
            writer.refused = "ALTER TABLE"
        else:
            writer.on_commit = compete
        with pytest.raises(sqlite3.OperationalError) as caught:
            _replay(writer, authoritative=True)
        assert not writer.in_transaction
        if fault == "inside the swap":
            assert "refused" in str(caught.value)
        else:
            assert refilling and db._is_sqlite_busy_error(caught.value)
            rival.execute("ROLLBACK")
        assert settings() == before
        assert _state(conn) == old
        assert _schema(conn, *ATTRIBUTION_TABLES, "session_entries") == schema
        writer.refused = writer.on_commit = None
        assert _replay(writer, authoritative=True) == end
        assert _state(conn) == _expected(old, authoritative=True, end=end)
        assert _leftovers(conn) == []
    finally:
        rival.close()
        writer.close()


def test_a_replay_refuses_a_callers_open_transaction(glue):
    """Detects: a caller's unfinished change committed by a replay, or one
    that runs for half a minute inside a caller's transaction."""
    _ns, G, conn = glue
    _replay_journal()
    conn.execute("INSERT INTO cache_meta VALUES ('mine', '1')")
    with pytest.raises(RuntimeError):
        G.rehydrate_claude_attribution(conn, authoritative=True)
    assert conn.in_transaction
    conn.rollback()
    assert G.rehydrate_claude_attribution(conn, authoritative=True)
    assert not conn.in_transaction


class _FailingSegment:
    """A journal segment whose reads end or fail after ``good`` of them."""

    def __init__(self, handle, good, fault):
        self._handle, self._good, self._fault = handle, good, fault

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self._handle.close()

    def seek(self, *args):
        return self._handle.seek(*args)

    def read(self, size):
        self._good -= 1
        if self._good >= 0:
            return self._handle.read(size)
        if self._fault == "short read":
            return b""
        raise OSError(5, "Input/output error")


@pytest.mark.parametrize("during", ["comparison", "refill", "suffix"])
@pytest.mark.parametrize("fault", [
    "short read", "read error", "missing segment"])
def test_an_unreadable_journal_changes_nothing(
        glue, monkeypatch, during, fault):
    """Detects: every decision after a failed read dropped from the store,
    and its costs moved to another account, because a journal that could not
    be read passed for a shorter one."""
    import _cctally_journal as jr
    _ns, G, conn = glue
    _limits(monkeypatch, *SMALL_LIMITS)
    first, second, end = _replay_journal()
    healthy = _expected(NOTHING, authoritative=True, end=end)
    _put(conn, {
        # Nothing calls for a refill before the last record is compared.
        "comparison": healthy,
        "refill": _swapped_accounts(healthy),
        "suffix": _incremental_starts(first, second, end)[
            "an older cursor"]}[during])
    old = _state(conn)
    monkeypatch.setattr(jr, "_SEGMENT_READ_CHUNK", 400)
    real, opened = jr._open_segment_for_read, []

    def fail(path):
        name = os.path.basename(path)
        # A refill is under way once its first batch is committed: the pass
        # that then opens the last segment is the refill's own.
        if name != end[0] or (
                during != "comparison" and not _filled(conn)):
            return real(path)
        opened.append(name)
        if fault == "missing segment":
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return _FailingSegment(real(path), 3, fault)

    def _filled(handle):
        return any(
            handle.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone()
            for name in _leftovers(handle))
    monkeypatch.setattr(jr, "_open_segment_for_read", fail)
    writer = _watched()
    try:
        assert G.rehydrate_claude_attribution(
            writer, authoritative=during != "suffix") is None
        assert opened, "the fault was never met"
        assert not writer.in_transaction
        assert _state(conn) == old
        assert _leftovers(conn) == []
    finally:
        writer.close()
    monkeypatch.setattr(jr, "_open_segment_for_read", real)
    assert _replay(conn, authoritative=during != "suffix") == end


@pytest.mark.parametrize("fault", ["unreadable end", "missing segment"])
def test_an_unreadable_journal_end_is_not_a_shorter_journal(
        glue, monkeypatch, fault):
    """Detects: the same loss when it is the end of the journal, or its last
    segment, that cannot be found."""
    import _cctally_journal as jr
    _ns, G, conn = glue
    _first, _second, end = _replay_journal()
    _put(conn, _expected(NOTHING, authoritative=True, end=end))
    old = _state(conn)
    if fault == "unreadable end":
        def broken(*_args):
            raise OSError(5, "Input/output error")
        monkeypatch.setattr(jr, "_complete_line_offset", broken)
    else:
        real = jr.list_segments
        monkeypatch.setattr(jr, "journal_high_water", lambda: end)
        monkeypatch.setattr(jr, "list_segments", lambda: [
            name for name in real() if name != end[0]])
    assert G.rehydrate_claude_attribution(conn, authoritative=True) is None
    assert not conn.in_transaction
    assert _state(conn) == old


def test_a_refill_keeps_the_schema_and_the_doctor_line_current(
        glue, monkeypatch, tmp_path):
    """Detects: a slow or silent store after a rebuild (an index or trigger
    lost with the old table), a second rebuild that fails on the renamed
    table, and a doctor cost line that still shows the accounts from before
    the replay."""
    import _cctally_db as db
    import _cctally_doctor as doctor
    _ns, _G, conn = glue
    _limits(monkeypatch, *SMALL_LIMITS)
    first, second, end = _replay_journal()
    fresh = sqlite3.connect(str(tmp_path / "fresh.db"))
    db._apply_cache_schema(fresh)
    want = _schema(fresh, *ATTRIBUTION_TABLES)
    fresh.close()
    linked = _schema(conn, "session_entries")
    healthy = _expected(NOTHING, authoritative=True, end=end)
    for tag in (1, 2, 4, 5, 7):
        row = _insert_row(conn, path="/p/s.jsonl", offset=tag,
                          msg_id=f"m{tag}", req_id=f"r{tag}", account=None)
        conn.execute("UPDATE session_entries SET attribution_decision_key=?"
                     " WHERE id=?", (_key(tag), row))
    # The live rows gave every cost to another account, m7's to a real one.
    wrong = _swapped_accounts(healthy)
    _put(conn, wrong)
    monkeypatch.setattr(doctor, "_CLAUDE_COST_ATTRIBUTION_MEMO", {})
    now = _dt.datetime(2026, 10, 9, 13, tzinfo=_dt.timezone.utc)
    shown = doctor._gather_claude_cost_attribution(now)
    assert (shown["totalRows"], shown["fallbackUnattributedRows"]) == (5, 0)
    assert doctor._CLAUDE_COST_ATTRIBUTION_MEMO, "no memo to go stale"
    assert _replay(conn, authoritative=True) == end
    current = doctor._gather_claude_cost_attribution(now)
    assert current == doctor._gather_claude_cost_attribution(
        now, force_cold=True)
    assert (current["totalRows"], current["fallbackUnattributedRows"]) == (
        5, 1)
    assert _schema(conn, *ATTRIBUTION_TABLES) == want
    assert _schema(conn, "session_entries") == linked
    _put(conn, wrong)
    assert _replay(conn, authoritative=True) == end
    assert _state(conn)["decisions"] == healthy["decisions"]
    assert _schema(conn, *ATTRIBUTION_TABLES) == want
    assert _schema(conn, "session_entries") == linked
    # The replay writes itself what these three would have written, and
    # carries no other. A new trigger on either table must be taught to it.
    assert {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN"
        " (?, ?)", ATTRIBUTION_TABLES)} == {
            name for name in db.CLAUDE_ATTRIBUTION_REVISION_TRIGGERS
            if "_decision_" in name}


@pytest.fixture
def w9(monkeypatch):
    """The checkpoint module with fresh policies and a hand-moved clock; a
    sleep moves the clock."""
    import _lib_wal_checkpoint as wal
    monkeypatch.delenv(wal.DISABLE_ENV, raising=False)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(wal, "CLOCK", lambda: clock.now)
    monkeypatch.setattr(
        wal, "time", SimpleNamespace(
            monotonic=lambda: clock.now, time=_time.time,
            sleep=lambda s: setattr(clock, "now", clock.now + s)))
    wal.reset_policies()
    yield wal, clock
    wal.reset_policies()


def test_a_batch_checkpoint_ignores_the_cooldown_and_leaves_it_alone(
        w9, tmp_path):
    """Detects: a refill whose WAL grows by every batch, because one reader
    held up the first checkpoint and the policy then waits a minute; and a
    refill whose own attempts postpone or hasten the checkpoints of every
    later sync."""
    wal, clock = w9
    db_path = tmp_path / "store.db"
    writer = sqlite3.connect(db_path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t (b BLOB)")
    writer.commit()
    reader = sqlite3.connect(db_path)

    def write(nbytes):
        writer.execute("INSERT INTO t VALUES (randomblob(?))", (nbytes,))
        writer.commit()
    try:
        assert wal.checkpoint_batch(writer) is True, "without W9 too"
        assert os.path.getsize(f"{db_path}-wal") == 0
        assert wal.arm(writer)
        policy = wal.policy_for(writer)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM t").fetchone()
        write(17 << 20)
        wal.after_commit(writer)  # an ordinary attempt the reader defeats
        assert policy.last_attempt_unsuccessful

        def answers():
            return (policy.size_due(), policy.timer_due(), policy.pending,
                    policy.last_attempt, policy.last_attempt_unsuccessful,
                    policy.last_result)
        write(1 << 20)
        before, started = answers(), clock.now
        counted = policy.frames_since_attempt
        assert wal.checkpoint_batch(writer) is False
        assert clock.now - started == 2.0
        clock.now = started
        assert answers() == before
        assert policy.frames_since_attempt > counted, "the batch's frames"
        reader.rollback()
        writer.execute("BEGIN")
        assert wal.checkpoint_batch(writer) is False, "in a transaction"
        writer.rollback()
        clock.now += 1
        assert wal.checkpoint_batch(writer) is True
        assert clock.now == started + 1, "a complete one waits for nothing"
        assert not policy.pending and not policy.last_attempt_unsuccessful
        assert policy.last_attempt == clock.now
        assert policy.frames_since_attempt == 0
        token = policy.begin_attempt("terminal")
        assert policy.begin_attempt("batch") is None, "one at a time"
        policy.release_attempt(token)
    finally:
        reader.close()
        writer.close()


def _bulk_journal(rows, per_op=60):
    """``rows`` decisions with unordered keys, and their coordinates."""
    account = accts.account_key("claude", "A")
    return _append_in(10, *(
        _op_at(f"10:{number:02d}", [
            ["k1", f"m{(n * 7919) % 100_003:06d}", f"r{n}", None]
            for n in range(number * per_op, (number + 1) * per_op)],
            account=account) for number in range(rows // per_op)))


@pytest.mark.parametrize("secure_delete, armed", [(0, True), (1, False)])
def test_a_refill_keeps_the_wal_small(
        glue, w9, monkeypatch, secure_delete, armed):
    """Detects: `cctally cache-sync --rebuild` writing hundreds of megabytes
    in one transaction, so that every other command that writes fails with
    `database is locked`; also with the SQLite of Debian and Ubuntu, which
    zeroes every page the old table frees; and also beside a command that
    reads while each checkpoint runs, which lets it finish and still keeps
    the WAL from starting over."""
    import _cctally_core as core
    wal, clock = w9
    _ns, _G, conn = glue
    end = _bulk_journal(3_000)
    healthy = _expected(NOTHING, authoritative=True, end=end)
    sizes = {}
    for name, fill in (("batches", 200), ("one batch", 1_000_000)):
        _limits(monkeypatch, 200, fill)
        _put(conn, _swapped_accounts(healthy))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer, peak = _watched(), [0]
        reader, met = sqlite3.connect(str(core.CACHE_DB_PATH)), [0]

        def passive(conn, _real=wal.run_passive_checkpoint):
            if met[0] != writer.commits:  # the first one after a commit
                met[0] = writer.commits
                reader.rollback()
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM cache_meta").fetchall()
            return _real(conn)

        def wait(seconds):
            clock.now += seconds
            reader.rollback()
        try:
            writer.execute(f"PRAGMA secure_delete={secure_delete}").fetchall()
            assert not armed or wal.arm(writer)
            writer.on_commit = lambda when, _n: peak.append(
                os.path.getsize(f"{core.CACHE_DB_PATH}-wal"))
            with monkeypatch.context() as patch:
                patch.setattr(wal, "run_passive_checkpoint", passive)
                patch.setattr(wal.time, "sleep", wait)
                patch.setattr(wal, "BATCH_RESTART_BUSY_MS", 0, raising=False)
                assert _replay(writer, authoritative=True) == end
        finally:
            reader.close()
            writer.close()
        assert _state(conn)["decisions"] == healthy["decisions"]
        sizes[name] = max(peak)
    assert 2 * sizes["batches"] < sizes["one batch"], sizes


def test_a_healthy_replay_writes_no_row_and_no_extra_checkpoint(
        glue, monkeypatch):
    """Detects: a rebuild of a healthy store that deletes and writes every
    decision again, which is what kept other commands out for half a minute;
    and an ordinary sync that checkpoints after every file."""
    import _lib_wal_checkpoint as wal
    _ns, _G, conn = glue
    first, second, end = _replay_journal()
    calls = []
    monkeypatch.setattr(wal, "checkpoint_batch",
                        lambda _conn: calls.append(1) or True, raising=False)
    _put(conn, _expected(NOTHING, authoritative=True, end=end))
    conn.execute("CREATE TEMP TABLE touched (what TEXT)")
    for table in ATTRIBUTION_TABLES:
        for event in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(
                f"CREATE TEMP TRIGGER t_{table}_{event} AFTER {event} ON"
                f" main.{table} BEGIN INSERT INTO touched VALUES"
                f" ('{event} {table}'); END")

    def roots():
        return conn.execute(
            "SELECT name, rootpage FROM main.sqlite_master WHERE tbl_name IN"
            " (?, ?) AND rootpage > 0 ORDER BY name",
            ATTRIBUTION_TABLES).fetchall()
    before = roots()
    assert _replay(conn, authoritative=True) == end
    assert conn.execute("SELECT * FROM touched").fetchall() == []
    assert roots() == before
    _put(conn, _incremental_starts(first, second, end)["an older cursor"])
    assert _replay(conn, authoritative=False) == end
    assert roots() == before and calls == []
    # A refill of the same store is what asks for them.
    _limits(monkeypatch, *SMALL_LIMITS)
    _put(conn, _incremental_starts(first, second, end)["an older cursor"])
    assert _replay(conn, authoritative=False) == end
    assert roots() != before and len(calls) >= 2


def test_a_replay_without_a_journal_leaves_no_decision(glue):
    """Detects: costs that keep following decisions nobody can check any
    more after the journal is gone, or a cursor that then hides a new
    journal's first records."""
    _ns, _G, conn = glue
    row = (_key(1), "k1", "m1", "r1", None, None, None, "a" * 32, "fallback",
           "pre_timeline", 1, "2026-10-09T10:10:00.000000Z", None, None,
           "observations-2026-10.jsonl", 0)
    _put(conn, {
        "decisions": {row[0]: row, _key(2): _with(
            row, decision_key=_key(2), decided_at_utc=(
                "2026-10-09T11:00:00.000000Z"))},
        "timeline": [("2026-10-09T10:00:00.000000Z", 1, None, row[14], 5)],
        "cursor": {"segment": row[14], "offset": 5, "rule": 0,
                   "admission": None},
        "conflicts": {"count": 3, "last_at": None}})
    before = _state(conn)
    for _again in range(2):
        assert _replay(conn, authoritative=True)[1] == 0
        after = _state(conn)
        assert (after["decisions"], after["timeline"], after["cursor"],
                after["conflicts"]) == ({}, [], None, None)
        assert after["revisions"] == {
            hour: count + (hour in ("2026-10-09T10", "2026-10-09T11"))
            for hour, count in before["revisions"].items()}
        assert after["generation"] == before["generation"]
        assert _leftovers(conn) == []


def _request(env):
    """A live-tail request for ``s1`` as the dashboard makes it."""
    import _cctally_cache as cc
    import _cctally_core as core
    conn = env.ns["open_cache_db"]()
    try:
        with core.establish_authority("request_writer"):
            return cc.sync_cache_request(conn, [str(env.root / "s1.jsonl")])
    finally:
        conn.close()


def _store_dump(env):
    """The whole store, so that any change shows."""
    conn = env.ns["open_cache_db"]()
    try:
        return (_state(conn), conn.execute(
            "SELECT name, rootpage, sql FROM sqlite_master").fetchall(),
            conn.execute("SELECT * FROM session_files").fetchall(),
            conn.execute("SELECT * FROM session_entries").fetchall(),
            conn.execute("SELECT key, value FROM cache_meta").fetchall())
    finally:
        conn.close()


@pytest.mark.parametrize("work", [
    "missing cursor", "long suffix", "replaced file"])
def test_a_live_tail_request_leaves_a_long_replay_to_the_owner(ing, work):
    """Detects: a dashboard request that stops answering for half a minute
    because it rebuilds the decision tables itself, or a store that nobody
    then repairs."""
    import _cctally_claude_attribution as G
    a = _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a")
    _sync(ing)
    _line(ing, "2026-10-09T10:02:00Z", "b")
    # Decides both rows and leaves the cursor behind them.
    _sync(ing)
    conn = ing.ns["open_cache_db"]()
    try:
        conn.execute("CREATE TABLE claude_cost_decisions_refill (x)")
        if work != "long suffix":
            conn.execute("DELETE FROM cache_meta WHERE key=?",
                         (G.CURSOR_KEY,))
        conn.commit()
    finally:
        conn.close()
    if work == "long suffix":
        _append(*(_decision_op(_k1(f"-{n}", f"+{n}"), account=a)
                  for n in range(3)))
        _limits(ing.mp, *SMALL_LIMITS)
    if work == "replaced file":
        # The size the store knows, so only the walk sees the new file.
        path = ing.root / "s1.jsonl"
        fresh = path.with_suffix(".new")
        fresh.write_bytes(path.read_bytes().replace(b"-b\"", b"-c\""))
        os.replace(fresh, path)
    else:
        _line(ing, "2026-10-09T10:03:00Z", "c")
    before, size = _store_dump(ing), _journal_size()
    result = _request(ing)
    assert result.pending == {"pending_global_flags"}
    assert result.ingested is False
    assert _store_dump(ing) == before and _journal_size() == size
    assert _sync(ing).deferred_reason is None
    assert "m-c" in _rows(ing)
    conn = ing.ns["open_cache_db"]()
    try:
        assert _leftovers(conn) == []
        assert _state(conn)["cursor"] is not None
    finally:
        conn.close()


def test_a_live_tail_request_ingests_without_a_journal(ing):
    """Detects: a live tail that waits for the owner's next sync although
    nothing has been decided yet and there is nothing to replay."""
    import _cctally_core as core
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a")
    for path in core.JOURNAL_DIR.glob("*.jsonl"):
        path.unlink()
    result = _request(ing)
    assert result.ingested and not result.pending
    assert set(_rows(ing)) == {"m-a"}


def test_a_live_tail_request_ingests_beside_an_interrupted_refill(ing):
    """Detects: a live tail that stops updating, or drops hundreds of
    megabytes inside a request, after a rebuild was interrupted."""
    _login("A")
    _clock(ing, "2026-10-09T10:05:00Z")
    _line(ing, "2026-10-09T10:01:00Z", "a")
    _sync(ing)
    _line(ing, "2026-10-09T10:02:00Z", "b")
    _sync(ing)
    conn = ing.ns["open_cache_db"]()
    try:
        conn.execute("CREATE TABLE claude_account_timeline_refill (x)")
        conn.commit()
        _line(ing, "2026-10-09T10:03:00Z", "c")
        result = _request(ing)
        assert result.ingested and not result.pending
        assert set(_rows(ing)) == {"m-a", "m-b", "m-c"}
        assert _leftovers(conn) == ["claude_account_timeline_refill"]
        _line(ing, "2026-10-09T10:04:00Z", "d")
        _sync(ing)
        assert _leftovers(conn) == []
    finally:
        conn.close()
