"""``cctally account attribute`` end to end (#500 Task 3).

Spec: ``docs/superpowers/specs/2026-08-14-500-codex-window-attribution-design.md``
§4, §4.1, §7, §7.2, §8, §8.5, §9, §10, and acceptance criteria AC1-AC16.

Everything here drives the REAL CLI as a subprocess against a real data
directory, because the thing under test is a command: its parser, its exit
codes, its envelope, and the durability of what it writes across
``db rebuild --db stats`` and ``cache-sync --rebuild --source codex``.

The store is built from real Codex rollout JSONL under a fake ``CODEX_HOME``,
never by hand-inserting cache rows. That is not fastidiousness — a store seeded
by SQL cannot survive ``cache-sync --rebuild --source codex`` at all, so AC7
would be untestable against it, and ``docs/codex-gotchas.md`` records an
implementation that passed 1,870 tests while stamping zero rows in production
precisely because its fixture could not tell working from not working.

Density, per spec §10: one Codex root, 32 weekly window groups, three jittered
raw resets per group so the tolerance-connected component matching is genuinely
exercised, one group carrying a real conflicting account through a durable
per-file decision, one Spark model-scoped pool, one 5-hour window, spend rows
backed by the same retained rollout files, and unattributed neighbours
overlapping the selected group.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import pathlib
import sqlite3
import subprocess

import pytest

UTC = dt.timezone.utc
REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN = REPO_ROOT / "bin" / "cctally"

WEEK_MINUTES = 10_080
FIVE_HOUR_MINUTES = 300
WEEKS = 32

#: The reset anchor of group 0. Every other weekly group is a multiple of seven
#: days behind it, offset by a per-group hour of jitter so neighbouring nominal
#: weeks OVERLAP — which is what makes the spend-adoption pass discriminate
#: rather than stamp everything it scans.
BASE_RESET = dt.datetime(2026, 8, 5, 4, 35, 6, tzinfo=UTC)

TARGET_GROUP = 5          # entirely unattributed; the spend rows live here
NATIVE_GROUP = 2          # a real conflicting account, via a durable file decision
DECOY_SPEND_GROUP = 20    # never selected; its spend must stay unattributed
SPLIT_GROUP = 12          # wide raw spellings; the only group that can SPLIT

#: The jitter offsets of one group's three provider spellings, in seconds.
#:
#: `SPLIT_GROUP` gets the wide set and every other group the narrow one. Both
#: form ONE tolerance-connected component while all three members exist, because
#: `_lib_quota.ResetAnchorComponents` unions transitively and each ADJACENT pair
#: of the wide set is inside `CODEX_RESET_ANCHOR_TOLERANCE_SECONDS = 600`. They
#: differ in what happens when the middle witness goes away: the wide set's two
#: survivors are 1,000s apart and re-derive as two components, while the narrow
#: set's survivors are 13s apart and stay one. A stored canonical anchor is what
#: the group key is built from, so two components is the only state that can
#: present an assertion with more than one candidate group.
_WIDE_OFFSETS = (0, 500, 1000)
_NARROW_OFFSETS = (0, 6, 13)

#: The groups the acceptance run selects. Contiguous, and bounded away from
#: their neighbours by nearly seven days, so a one-day pad on each side cannot
#: clip a neighbouring group and turn it into a partial-coverage refusal.
SELECTED = tuple(range(3, 9))

CODEX_ACCOUNT_ID = "acct-work"
CODEX_EMAIL = "work@example.com"
NATIVE_ACCOUNT_ID = "acct-native"
NATIVE_EMAIL = "native@example.com"


# ── the fixture ──────────────────────────────────────────────────────────────

def _b64(obj) -> str:
    raw = json.dumps(obj).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _auth_json(account_id: str, email: str) -> str:
    payload = {
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "pro",
        },
    }
    token = f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(payload)}.sig"
    return json.dumps({
        "OPENAI_API_KEY": None,
        "tokens": {"id_token": token, "access_token": "a", "refresh_token": "r"},
        "last_refresh": "2026-07-20T00:00:00Z",
    })


def _account_key(account_id: str, email: str) -> str:
    import _lib_accounts

    return _lib_accounts.account_key("codex", account_id + "\0" + email)


def _z(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def reset_at(index: int) -> dt.datetime:
    """Group ``index``'s canonical reset. Higher index is further in the past."""
    return (BASE_RESET - dt.timedelta(days=7 * index)
            + dt.timedelta(hours=index % 5))


def raw_resets(index: int) -> tuple[dt.datetime, ...]:
    """Three jittered provider spellings of one physical reset."""
    base = reset_at(index)
    offsets = _WIDE_OFFSETS if index == SPLIT_GROUP else _NARROW_OFFSETS
    return tuple(base + dt.timedelta(seconds=offset) for offset in offsets)


def captures(index: int) -> tuple[dt.datetime, ...]:
    """The three capture instants of group ``index``, latest first.

    All three sit in a two-hour cluster six days before the reset, so the
    clusters of two adjacent groups are nearly seven days apart and a selector
    padded by a day cannot straddle one.
    """
    base = reset_at(index) - dt.timedelta(days=6)
    return tuple(base - dt.timedelta(hours=k) for k in (0, 1, 2))


def _session_meta(ts: dt.datetime, session_id: str, thread_id: str) -> dict:
    return {
        "timestamp": _z(ts), "type": "session_meta",
        "payload": {
            "id": thread_id, "session_id": session_id, "source": "codex",
            "thread_source": thread_id, "cwd": "/synthetic/project",
            "model": "gpt-5", "instructions": "synthetic",
        },
    }


def _turn_context(ts: dt.datetime, model: str) -> dict:
    return {
        "timestamp": _z(ts), "type": "turn_context",
        "payload": {"model": model, "turn_id": f"turn-{_z(ts)}"},
    }


def _quota_event(ts: dt.datetime, *, reset: dt.datetime, used_percent: float,
                 window_minutes: int = WEEK_MINUTES, limit_name=None) -> dict:
    """A ``token_count`` event carrying quota evidence and NO spend.

    Quota and spend are deliberately never emitted from the same record, so the
    observation count and the accounting-row count are independent numbers a
    test can assert exactly.
    """
    return {
        "timestamp": _z(ts), "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "rate_limits": {
                    "limit_id": "codex",
                    "limit_name": limit_name,
                    "plan_type": "pro",
                    "primary": {
                        "used_percent": float(used_percent),
                        "window_minutes": int(window_minutes),
                        "resets_at": int(reset.timestamp()),
                    },
                },
            },
        },
    }


def _spend_event(ts: dt.datetime, tokens: int) -> dict:
    """A ``token_count`` event carrying spend and NO quota evidence."""
    return {
        "timestamp": _z(ts), "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": tokens, "cached_input_tokens": tokens // 4,
                    "output_tokens": tokens // 8, "reasoning_output_tokens": 0,
                    "total_tokens": tokens + tokens // 8,
                },
                "total_token_usage": {"total_tokens": tokens},
            },
        },
    }


def _write_rollout(home: pathlib.Path, name: str, records: list[dict]) -> pathlib.Path:
    path = home / "sessions" / "2026" / "08" / "01" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(rec, sort_keys=True) + "\n"
                for rec in sorted(records, key=lambda r: r["timestamp"])))
    return path


def _native_records() -> list[dict]:
    """The rollout ingested while ``auth.json`` names the native account."""
    records = [_session_meta(captures(NATIVE_GROUP)[-1] - dt.timedelta(minutes=5),
                             "22222222-2222-4222-8222-222222222222", "native")]
    # Earliest capture first, paired with the BASE raw spelling, so
    # "first sight wins" resolves the canonical anchor onto `reset_at(index)`
    # and the test can name a group without re-deriving the anchor rule.
    for slot, (capture, raw) in enumerate(
            zip(reversed(captures(NATIVE_GROUP)), raw_resets(NATIVE_GROUP))):
        records.append(_quota_event(
            capture, reset=raw, used_percent=10.0 + slot))
    # One accounting row inside that window, which the same durable per-file
    # decision stamps with the native account.
    records.append(_spend_event(
        reset_at(NATIVE_GROUP) - dt.timedelta(days=3), 40_000))
    return records


def _main_records(*, drop_split_bridge: bool = False) -> list[dict]:
    """Everything else, ingested with no ``auth.json`` — so unattributed.

    ``drop_split_bridge`` omits ``SPLIT_GROUP``'s middle raw spelling, which is
    the member whose presence unions that group's two outer spellings into one
    tolerance-connected component. Re-ingesting without it is how a test reaches
    the SPLIT resolution outcome through the real anchor derivation rather than
    by editing a stored anchor by hand.
    """
    records = [_session_meta(captures(WEEKS - 1)[-1] - dt.timedelta(minutes=5),
                             "11111111-1111-4111-8111-111111111111", "main")]
    for index in range(WEEKS):
        if index == NATIVE_GROUP:
            continue
        for slot, (capture, raw) in enumerate(
                zip(reversed(captures(index)), raw_resets(index))):
            if drop_split_bridge and index == SPLIT_GROUP and slot == 1:
                continue
            records.append(_quota_event(
                capture, reset=raw, used_percent=float(1 + slot + index % 7)))
    # A Spark model-scoped pool, ahead of the weekly series. The preceding
    # `turn_context` is what makes `_lib_codex_pools` classify it as a separate
    # pool rather than account weekly quota.
    spark_capture = BASE_RESET + dt.timedelta(days=13)
    records.append(_turn_context(spark_capture - dt.timedelta(minutes=1),
                                 "gpt-5.3-codex-spark"))
    records.append(_quota_event(
        spark_capture, reset=BASE_RESET + dt.timedelta(days=14),
        used_percent=33.0, limit_name="gpt-5.3-codex-spark"))
    records.append(_turn_context(spark_capture + dt.timedelta(minutes=1), "gpt-5"))
    # A 5-hour window, which is not account weekly quota either.
    records.append(_quota_event(
        BASE_RESET + dt.timedelta(hours=1),
        reset=BASE_RESET + dt.timedelta(hours=3), used_percent=8.0,
        window_minutes=FIVE_HOUR_MINUTES))
    # Six accounting rows in the INTERIOR of the target group's nominal week.
    target_start = reset_at(TARGET_GROUP) - dt.timedelta(minutes=WEEK_MINUTES)
    for offset in range(6):
        records.append(_spend_event(
            target_start + dt.timedelta(days=2, hours=offset),
            100_000 + offset * 1_000))
    # One decoy far outside any selected group.
    records.append(_spend_event(
        reset_at(DECOY_SPEND_GROUP) - dt.timedelta(days=3), 7_000))
    return records


def _cli(app_dir: pathlib.Path, codex_home: pathlib.Path, *args: str,
         extra_env=None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "CCTALLY_DATA_DIR": str(app_dir),
        "CODEX_HOME": str(codex_home),
        "CCTALLY_DISABLE_TELEMETRY": "1",
        "CCTALLY_DISABLE_UPDATE_CHECK": "1",
        # AC7 drives `cache-sync --rebuild`, which reaches the conversations
        # transcript probe. That probe clones copy-on-write and fails closed
        # when the filesystem cannot, which every hosted Linux workspace on
        # ext4/overlayfs does — so without this the two AC7 legs and the two
        # after the retraction exit 1 on Linux while passing on APFS. The seam
        # is guarded by PYTEST_CURRENT_TEST and is unreachable from production.
        "CCTALLY_TEST_CONVERSATION_PROBE_COPY": "1",
        "TZ": "Etc/UTC",
        **(extra_env or {}),
    }
    # Under the 120s pytest-timeout cap `bin/cctally-test-all` applies, so the
    # budget can actually fire and name the hung command instead of the test
    # dying first on a generic timeout.
    return subprocess.run(
        [str(BIN), *args], cwd=REPO_ROOT, env=env, text=True,
        capture_output=True, timeout=110, check=False,
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A built store plus the handles every test here needs."""
    from conftest import load_script, redirect_paths

    data = tmp_path / "data"
    ns = load_script()
    redirect_paths(ns, monkeypatch, data)
    app_dir = ns["_cctally_core"].APP_DIR

    home = tmp_path / "codex-provider"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))

    # Phase A: the native rollout, ingested while auth.json names its account.
    _write_rollout(home, "rollout-native.jsonl", _native_records())
    (home / "auth.json").write_text(_auth_json(NATIVE_ACCOUNT_ID, NATIVE_EMAIL))
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    # Phase B: everything else, with no auth.json, so it lands unattributed.
    # The native file's account is now a DURABLE per-file decision, so it keeps
    # its account through this sync and through both rebuilds.
    (home / "auth.json").unlink()
    _write_rollout(home, "rollout-main.jsonl", _main_records())
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    # The account the operator will assert has been observed at some point but
    # owns nothing yet — the ordinary shape for a second Codex account.
    import _cctally_journal as jr
    import _lib_journal as lj

    jr.append_record(lj.make_account_observe(
        at="2026-07-24T00:00:00Z", account_key=_account_key(
            CODEX_ACCOUNT_ID, CODEX_EMAIL),
        provider="codex", natural_id=CODEX_ACCOUNT_ID, email=CODEX_EMAIL,
        plan_type="pro", label="work", label_source="auto"))
    jr.append_record(lj.make_account_observe(
        at="2026-07-24T00:00:00Z", account_key="claude-only-account-key-0001",
        provider="claude", natural_id="uuid-claude", email="me@example.com",
        plan_type="max", label="mainclaude", label_source="auto"))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))

    return _Store(ns=ns, app_dir=app_dir, home=home,
                  account=_account_key(CODEX_ACCOUNT_ID, CODEX_EMAIL),
                  native=_account_key(NATIVE_ACCOUNT_ID, NATIVE_EMAIL))


class _Store:
    def __init__(self, *, ns, app_dir, home, account, native):
        self.ns = ns
        self.app_dir = app_dir
        self.home = home
        self.account = account
        self.native = native

    def cli(self, *args, extra_env=None):
        return _cli(self.app_dir, self.home, *args, extra_env=extra_env)

    def attribute(self, *args, ref="work", extra_env=None):
        return self.cli("account", "attribute", ref, *args, extra_env=extra_env)

    def json_attribute(self, *args, ref="work", extra_env=None):
        proc = self.attribute(*args, "--json", ref=ref, extra_env=extra_env)
        return proc, (json.loads(proc.stdout) if proc.stdout.strip() else None)

    # ── observation helpers ──────────────────────────────────────────────
    def _cache(self):
        return sqlite3.connect(str(self.app_dir / "cache.db"))

    def _stats(self):
        return sqlite3.connect(str(self.app_dir / "stats.db"))

    def entry_accounts(self):
        conn = self._cache()
        try:
            return [
                (str(row[0]), row[1]) for row in conn.execute(
                    "SELECT timestamp_utc, account_key FROM "
                    "codex_session_entries ORDER BY timestamp_utc, line_offset")
            ]
        finally:
            conn.close()

    def block_accounts(self):
        """Live block rows as ``{reset_iso: {account_key, ...}}``.

        ``orphaned_at IS NULL`` is the read model's own predicate: the sweep
        MARKS an obsolete block rather than deleting it, so a query without it
        would report a swept row as live.
        """
        conn = self._stats()
        try:
            out: dict = {}
            for reset, account in conn.execute(
                "SELECT resets_at_utc, account_key FROM quota_window_blocks "
                " WHERE source='codex' AND orphaned_at IS NULL"
            ):
                out.setdefault(str(reset), set()).add(account)
            return out
        finally:
            conn.close()

    def milestone_accounts(self):
        conn = self._stats()
        try:
            out: dict = {}
            for reset, account in conn.execute(
                "SELECT resets_at_utc, account_key FROM "
                "quota_percent_milestones "
                " WHERE source='codex' AND orphaned_at IS NULL"
            ):
                out.setdefault(str(reset), set()).add(account)
            return out
        finally:
            conn.close()

    def attribution_rows(self):
        conn = self._cache()
        try:
            return [
                (str(row[0]), str(row[1]), row[2]) for row in conn.execute(
                    "SELECT op_id, account_key, retracted_by_op_id "
                    "  FROM codex_window_attributions ORDER BY op_id")
            ]
        finally:
            conn.close()

    def journal_ops(self, kind: str | None = None):
        journal_dir = self.app_dir / "journal"
        out = []
        for segment in sorted(journal_dir.glob("*.jsonl")):
            for line in segment.read_text().splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("t") != "op":
                    continue
                if kind is None or rec.get("payload", {}).get("kind") == kind:
                    out.append(rec)
        return out

    def journal_size(self):
        journal_dir = self.app_dir / "journal"
        return sum(p.stat().st_size for p in sorted(journal_dir.glob("*.jsonl")))

    def dump(self):
        """A logical dump of both axes, comparable across either rebuild."""
        return {
            "entries": self.entry_accounts(),
            "blocks": {k: sorted(v, key=lambda x: (x is None, x))
                       for k, v in self.block_accounts().items()},
            "milestones": {k: sorted(v, key=lambda x: (x is None, x))
                           for k, v in self.milestone_accounts().items()},
            "attributions": self.attribution_rows(),
        }


def _selector(indices=SELECTED) -> tuple[str, str]:
    """A half-open ``[since, until)`` that covers ``indices`` entirely."""
    earliest = min(min(captures(i)) for i in indices)
    latest = max(max(captures(i)) for i in indices)
    return (_z(earliest - dt.timedelta(days=1)),
            _z(latest + dt.timedelta(days=1)))


def _reset_iso(index: int) -> str:
    return reset_at(index).astimezone(UTC).isoformat()


# ── AC1 / AC2 / AC5 / AC7 / AC8: the acceptance test ─────────────────────────

def test_apply_retract_survives_stats_and_cache_rebuilds(store):
    since, until = _selector()

    # Preview writes nothing at all. Both witnesses are taken BEFORE the
    # preview runs: a dump captured afterwards cannot see a preview-induced
    # change, so it would assert nothing about the preview at all.
    journal_before = store.journal_size()
    before = store.dump()
    proc, payload = store.json_attribute("--since", since, "--until", until)
    assert proc.returncode == 0, proc.stderr
    assert payload["schemaVersion"] == 1
    assert payload["status"] == "preview"
    assert payload["mode"] == "attribute"
    assert payload["source"] == "codex"
    assert payload["account"]["accountKey"] == store.account
    assert payload["summary"] == {
        "selectedGroups": len(SELECTED), "eligibleGroups": len(SELECTED),
        "noOpGroups": 0, "refusedGroups": 0, "blockingRefusedGroups": 0,
    }
    assert payload["actions"] == {
        "journalOpsAppended": 0, "quotaGroupsUpdated": 0, "spendRowsUpdated": 0,
    }
    assert {group["group"]["canonicalResetsAtUtc"] for group in payload["groups"]} == {
        _reset_iso(index) for index in SELECTED}
    for group in payload["groups"]:
        assert group["disposition"] == "eligible"
        assert len(group["group"]["rawResetsAtUtc"]) == 3, (
            "three jittered provider spellings, one physical component")
    assert store.journal_size() == journal_before
    assert store.dump() == before, "the preview writes no derived row either"

    # Apply.
    proc, payload = store.json_attribute(
        "--since", since, "--until", until, "--yes")
    assert proc.returncode == 0, proc.stderr
    assert payload["status"] == "applied"
    assert payload["actions"]["journalOpsAppended"] == len(SELECTED)
    assert payload["actions"]["spendRowsUpdated"] == 6
    assert payload["actions"]["quotaGroupsUpdated"] == len(SELECTED)

    entries = store.entry_accounts()
    assert sum(1 for _ts, acct in entries if acct == store.account) == 6
    # The decoy outside every selected group stays unattributed, and the
    # natively-decided row keeps its own account.
    assert sum(1 for _ts, acct in entries if acct is None) == 1
    assert sum(1 for _ts, acct in entries if acct == store.native) == 1

    blocks = store.block_accounts()
    for index in SELECTED:
        assert blocks[_reset_iso(index)] == {store.account}
    assert blocks[_reset_iso(NATIVE_GROUP)] == {store.native}
    milestones = store.milestone_accounts()
    assert milestones[_reset_iso(TARGET_GROUP)] == {store.account}

    # Unrelated groups, the Spark pool and the 5-hour window are untouched.
    untouched = {
        reset: accounts for reset, accounts in blocks.items()
        if reset not in {_reset_iso(i) for i in SELECTED}
    }
    assert untouched, "the fixture must carry groups outside the selector"
    assert store.account not in {
        account for accounts in untouched.values() for account in accounts}

    applied = store.dump()
    assert applied != before

    # AC7, first leg.
    proc = store.cli("db", "rebuild", "--db", "stats")
    assert proc.returncode == 0, proc.stderr
    assert store.dump() == applied

    # AC7, second leg.
    proc = store.cli("cache-sync", "--rebuild", "--source", "codex")
    assert proc.returncode == 0, proc.stderr
    assert store.dump() == applied

    # AC8: retraction recomputes as if the assertion had never been recorded.
    proc, payload = store.json_attribute(
        "--since", since, "--until", until, "--retract", "--yes")
    assert proc.returncode == 0, proc.stderr
    assert payload["status"] == "applied"
    assert payload["mode"] == "retract"
    assert payload["actions"]["journalOpsAppended"] == len(SELECTED)

    retracted = store.dump()
    assert retracted["entries"] == before["entries"], (
        "the spend axis returns to its per-file baseline")
    assert retracted["blocks"] == before["blocks"]
    assert retracted["milestones"] == before["milestones"]
    assert all(row[2] for row in retracted["attributions"]), (
        "the assertion records survive, tombstoned")

    proc = store.cli("db", "rebuild", "--db", "stats")
    assert proc.returncode == 0, proc.stderr
    assert store.dump() == retracted
    proc = store.cli("cache-sync", "--rebuild", "--source", "codex")
    assert proc.returncode == 0, proc.stderr
    assert store.dump() == retracted


# ── AC9: idempotency ─────────────────────────────────────────────────────────

def test_a_second_identical_apply_appends_nothing_and_updates_nothing(store):
    since, until = _selector()
    assert store.attribute("--since", since, "--until", until,
                           "--yes").returncode == 0
    after_first = store.dump()
    size = store.journal_size()

    proc, payload = store.json_attribute(
        "--since", since, "--until", until, "--yes")
    assert proc.returncode == 0, proc.stderr
    assert payload["status"] == "noop"
    assert payload["summary"]["noOpGroups"] == len(SELECTED)
    assert payload["summary"]["eligibleGroups"] == 0
    assert payload["actions"] == {
        "journalOpsAppended": 0, "quotaGroupsUpdated": 0, "spendRowsUpdated": 0,
    }
    assert store.journal_size() == size, "the journal high-water is unchanged"
    assert store.dump() == after_first


# ── AC3 / AC4 / AC11: the refusal matrix ─────────────────────────────────────

def test_a_group_with_a_different_real_account_is_refused(store):
    since, until = _selector((NATIVE_GROUP,))
    proc, payload = store.json_attribute("--since", since, "--until", until)
    assert proc.returncode == 2
    assert payload["summary"]["refusedGroups"] == 1
    codes = payload["groups"][0]["refusalCodes"]
    assert codes[0] == "native_account_conflict", codes
    # That group's own accounting row carries the same native account, so the
    # spend leg refuses independently. Both codes are reported; refusal is not
    # first-cause-only.
    assert codes == ["native_account_conflict", "spend_account_conflict"]
    assert payload["groups"][0]["nativeAccountKeys"] == [store.native]


def test_a_partially_covered_group_is_refused_rather_than_split(store):
    """AC2. The group's whole extent is reported, so the operator can see the
    range they need rather than guessing at it."""
    target = captures(TARGET_GROUP)
    since = _z(min(target) + dt.timedelta(minutes=30))
    until = _z(max(target) + dt.timedelta(days=1))
    proc, payload = store.json_attribute("--since", since, "--until", until)
    assert proc.returncode == 2
    refused = [g for g in payload["groups"] if g["disposition"] == "refused"]
    assert refused, payload["groups"]
    assert any("partial_group" in g["refusalCodes"] for g in refused)


# ── AC13: ownership change with no operator retraction ───────────────────────

def test_native_evidence_arriving_later_moves_both_axes(store):
    """Assert A, then let ordinary ingest supply native evidence naming another
    account for the same group, with NO operator retraction. Both axes must end
    on the native account (spec §7.1)."""
    since, until = _selector()
    assert store.attribute("--since", since, "--until", until,
                           "--yes").returncode == 0
    assert sum(1 for _ts, acct in store.entry_accounts()
               if acct == store.account) == 6

    # A new rollout carrying one more capture of the target group, ingested
    # while auth.json names the native account.
    (store.home / "auth.json").write_text(
        _auth_json(NATIVE_ACCOUNT_ID, NATIVE_EMAIL))
    _write_rollout(store.home, "rollout-late.jsonl", [
        _session_meta(captures(TARGET_GROUP)[0] + dt.timedelta(minutes=1),
                      "33333333-3333-4333-8333-333333333333", "late"),
        _quota_event(captures(TARGET_GROUP)[0] + dt.timedelta(minutes=2),
                     reset=raw_resets(TARGET_GROUP)[0], used_percent=42.0),
    ])
    proc = store.cli("cache-sync", "--source", "codex")
    assert proc.returncode == 0, proc.stderr

    blocks = store.block_accounts()
    assert blocks[_reset_iso(TARGET_GROUP)] == {store.native}, (
        "the percentage axis reverts by construction")
    assert sum(1 for _ts, acct in store.entry_accounts()
               if acct == store.account) == 0, (
        "and the spend axis must not be stranded on the asserted account")

    # Leaving them NULL would satisfy the assertion above and still break AC13,
    # which asks for both axes to end on the SAME account. Name it.
    window_start = reset_at(TARGET_GROUP) - dt.timedelta(minutes=WEEK_MINUTES)
    window_end = reset_at(TARGET_GROUP)
    inside = [
        account for timestamp, account in store.entry_accounts()
        if window_start <= dt.datetime.fromisoformat(
            timestamp.replace("Z", "+00:00")) < window_end
    ]
    assert len(inside) == 6, inside
    assert set(inside) == {store.native}, (
        "both axes end on the account the provider named")


# ── §8.5: recovery from a crash after the append ─────────────────────────────

def test_a_crash_after_the_append_recovers_without_a_duplicate_op(store):
    """The journal holds the truth and the derived state does not.

    Simulated faithfully rather than mocked: the ops are appended exactly as
    the apply sequence appends them, and nothing else runs. A rerun must land
    them, finish the cache and stats steps, report ``recovered``, and append no
    duplicate — because an already-asserted group plans as a no-op.
    """
    import _cctally_journal as jr
    import _lib_journal as lj

    since, until = _selector()
    _proc, payload = store.json_attribute("--since", since, "--until", until)
    groups = [g["group"] for g in payload["groups"]]
    assert len(groups) == len(SELECTED)

    jr.append_records([
        lj.make_codex_window_attribution(
            at="2026-08-14T00:00:00Z", account_key=store.account,
            source_root_key=group["sourceRootKey"],
            logical_limit_key=group["logicalLimitKey"],
            observed_slot=group["observedSlot"],
            window_minutes=int(group["windowMinutes"]),
            raw_resets_at_utc=list(group["rawResetsAtUtc"]),
            canonical_resets_at_utc=group["canonicalResetsAtUtc"],
        )
        for group in groups
    ])
    assert store.attribution_rows() == [], (
        "the derived table has not seen the records yet, which is the state a "
        "crash after the append leaves behind")
    ops_before = len(store.journal_ops("codex_window_attribution"))

    proc, payload = store.json_attribute(
        "--since", since, "--until", until, "--yes")
    assert proc.returncode == 0, proc.stderr
    assert payload["status"] == "recovered"
    assert payload["actions"]["journalOpsAppended"] == 0
    assert len(store.journal_ops("codex_window_attribution")) == ops_before
    assert len(store.attribution_rows()) == len(SELECTED)
    assert sum(1 for _ts, acct in store.entry_accounts()
               if acct == store.account) == 6, (
        "the recovery completes the cache and stats steps it never reached")


# ── the cross-axis reconcile invariant ───────────────────────────────────────

def test_both_axes_name_the_same_account_for_every_attributed_window(store):
    """AX1: a live Codex block naming a real account and the accounting rows
    inside its nominal window must not name a DIFFERENT real account.

    This is a reconcile invariant rather than an assertion about one group, and
    it lives here rather than in `bin/cctally-reconcile-test` for the reason
    `tests/test_accounts_reconcile_invariants.py` already states about its own
    per-account invariants: that harness reconciles two SUBCOMMANDS' JSON over
    shared fixtures, and this one reconciles two derived tables. It is also the
    invariant a stranded spend stamp breaks, which is the §7.1 failure mode.
    """
    since, until = _selector()
    assert store.attribute("--since", since, "--until", until,
                           "--yes").returncode == 0

    stats = sqlite3.connect(str(store.app_dir / "stats.db"))
    try:
        blocks = [
            (str(row[0]), str(row[1]), int(row[2]))
            for row in stats.execute(
                "SELECT resets_at_utc, account_key, window_minutes "
                "  FROM quota_window_blocks "
                " WHERE source='codex' AND orphaned_at IS NULL")
            if row[1] and row[1] != "unattributed"
        ]
    finally:
        stats.close()
    assert blocks, "the invariant must have something to check"

    cache = sqlite3.connect(str(store.app_dir / "cache.db"))
    try:
        entries = [
            (str(row[0]), row[1]) for row in cache.execute(
                "SELECT timestamp_utc, account_key FROM codex_session_entries")
        ]
    finally:
        cache.close()

    violations = []
    for reset_iso, account, window_minutes in blocks:
        reset = dt.datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        start = reset - dt.timedelta(minutes=window_minutes)
        for timestamp, entry_account in entries:
            if not entry_account or entry_account == "unattributed":
                continue
            instant = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if start <= instant < reset and entry_account != account:
                violations.append((reset_iso, account, timestamp, entry_account))
    assert violations == [], violations


# ── T3-11: a nullable stored anchor must not journal the string "None" ───────

# ── T3-13 / T3-14: what the two renders say about a run that wrote nothing ───

# ── T3-12: the human render is bounded and names the blocking count ──────────

def _synthetic_group(index: int, *, disposition: str, codes=()) -> dict:
    return {
        "group": {
            "sourceRootKey": "root", "logicalLimitKey": "limit",
            "observedSlot": "primary", "windowMinutes": 10_080,
            "canonicalResetsAtUtc": f"2026-01-{index % 28 + 1:02d}T00:00:00Z",
            "rawResetsAtUtc": [],
        },
        "disposition": disposition, "nativeAccountKeys": [],
        "assertionAccountKeys": [], "observationCount": 1,
        "spendCandidateCount": 0, "refusalCodes": list(codes),
        "assertionOpIds": [],
    }


def test_the_human_render_caps_refused_rows_and_names_the_blocking_count(capsys):
    """605 selected groups on the maintainer's real store, 539 of them out of
    scope. One row each buries the handful that need a decision, and a summary
    naming only ``refused`` cannot tell a blocking refusal from a skipped
    out-of-scope window."""
    import _cctally_account as account_mod

    groups = [_synthetic_group(i, disposition="refused", codes=("not_weekly",))
              for i in range(120)]
    groups.append(_synthetic_group(999, disposition="refused",
                                   codes=("partial_group",)))
    payload = {
        "status": "refused", "mode": "attribute", "source": "codex",
        "account": {"accountKey": "k" * 32, "accountLabel": "work"},
        "selector": {"since": "2026-01-01T00:00:00Z",
                     "until": "2026-08-01T00:00:00Z", "untilSpecified": True},
        "summary": {"selectedGroups": len(groups), "eligibleGroups": 0,
                    "noOpGroups": 0, "refusedGroups": len(groups),
                    "blockingRefusedGroups": 1},
        "groups": groups, "actions": dict(account_mod._ATTRIBUTE_NO_ACTIONS),
        "errors": [],
    }
    account_mod._attribute_render(payload, requested_apply=True)
    out = capsys.readouterr().out
    body = out.splitlines()
    reset_rows = [line for line in body if line.startswith("2026-01-")]
    assert len(reset_rows) == account_mod._ATTRIBUTE_REFUSED_ROW_CAP, len(reset_rows)
    assert f"{len(groups) - len(reset_rows)} more" in out, out
    assert "1 blocking" in out, out


def test_a_heal_fence_defers_the_apply_as_recorded_pending(store, capsys):
    """#982 R3 (c): while a Codex heal holds its population, the apply's
    strict reconciliation refuses with ``deferred_heal`` and the command ends
    `recordedPending` with no spend stamped; a rerun after the heal finishes
    it. Detects: an operator apply stamping window spend over a store the
    heal has not finished ingesting (a one-way stamp nothing revisits)."""
    since, until = _selector()
    conn = store._cache()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, ?)",
            ("codex_heal_walk", json.dumps({
                "v": 1, "mode": "history", "phase": "units",
                "population": ["/heal/elsewhere/rollout.jsonl"]})))
        conn.commit()
    finally:
        conn.close()
    argv = ["account", "attribute", "work", "--since", since, "--until",
            until, "--yes", "--json"]
    store.ns["main"](argv)
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "recordedPending", payload
    assert "deferred_heal" in payload["errors"][0]["message"], payload
    assert store.account not in {
        account for _ts, account in store.entry_accounts()}, (
        "spend moved while the heal fence held")
    conn = store._cache()
    try:
        conn.execute("DELETE FROM cache_meta WHERE key='codex_heal_walk'")
        conn.commit()
    finally:
        conn.close()
    store.ns["main"](argv)
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] in ("applied", "recovered"), payload
    assert store.account in {
        account for _ts, account in store.entry_accounts()}


@pytest.mark.parametrize("status", ["contended", "unavailable"])
def test_attribute_reports_pending_for_an_unapplied_projection(
    monkeypatch, status,
):
    """Detects an attribution reported ``applied`` over a projection that
    never ran: only ``current`` and ``published`` finish; any other status is
    handed back so the caller reports ``recordedPending`` with that status in
    its existing message (a rerun completes it)."""
    from conftest import load_script

    load_script()
    import _cctally_account
    import _cctally_cache
    import _cctally_quota

    monkeypatch.setattr(
        _cctally_cache, "codex_model_resolution_pending_now", lambda: False)
    results = iter([status, "published", "current"])
    monkeypatch.setattr(
        _cctally_quota, "reconcile_codex_quota_projection",
        lambda: _cctally_quota.QuotaProjectionResult(
            None, 0, 0, 0, 0, 0, 0, status=next(results)))

    assert _cctally_account._attribute_publish_projection() == status
    assert _cctally_account._attribute_publish_projection() is None
    assert _cctally_account._attribute_publish_projection() is None
