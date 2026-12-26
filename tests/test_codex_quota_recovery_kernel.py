"""#973: the pure placement kernel for retained Codex quota occurrences.

Every test here names the stored-data failure it detects in the quota history
that `bin/_lib_codex_quota_recovery.place` decides. The kernel is pure, so the
tests build occurrences in memory and run in-process (test policy 4).
"""
from __future__ import annotations

import itertools
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))

import _lib_codex_quota_recovery as K  # noqa: E402

DOMAIN = K.domain_for("root-a", "/codex/s/rollout.jsonl", dated_counterpart=None)
LIMIT = '{"limitId":"codex","observedSlot":"primary","source":"codex","sourceRootKey":"root-a","windowMinutes":10080}'
CERT = K.RawCertificate(complete=True, unique=True)


def payload(percent, *, captured="2026-07-15T10:00:00+00:00",
            reset="2026-07-20T00:00:00+00:00", limit=LIMIT, minutes=10080,
            offset=0, account=None):
    out = {
        "source": "codex", "source_root_key": "root-a",
        "source_path": "/codex/s/rollout.jsonl", "line_offset": offset,
        "captured_at_utc": captured, "observed_slot": "primary",
        "logical_limit_key": limit, "limit_id": "codex", "limit_name": "codex",
        "window_minutes": minutes, "used_percent": float(percent),
        "resets_at_utc": reset, "plan_type": "pro",
        "individual_limit_json": None, "reached_type": None,
        "observed_model": None,
    }
    if account is not None:
        out["account"] = account
    return out


_SEQ = itertools.count(1)


def occ(kind, offset, percent, *, oid=None, coord=None, pred=None,
        cert=None, **kw):
    p = payload(percent, offset=offset, **kw)
    if coord is None and kind in ("obs", "transition", "evidence"):
        coord = ("observations-2026-07.jsonl", next(_SEQ) * 100)
    cls = K.reading_class(p)
    digest = K.payload_digest(p)
    if oid is None:
        oid = (f"o:{kind}-{offset}-{percent}-{coord}" if coord is not None
               else K.local_occurrence_id(kind, DOMAIN, (offset, p["logical_limit_key"]),
                                          cls.digest(), digest))
    return K.Occurrence(
        occurrence_id=oid, domain=DOMAIN,
        identity=("root-a", "/codex/s/rollout.jsonl"),
        key=(offset, p["logical_limit_key"]), cls=cls, kind=kind,
        coordinate=coord, predecessor=pred,
        certificate=cert if cert is not None else (
            CERT if kind == "transition" else None),
        payload_digest=digest, payload=p)


def pred_of(o):
    return K.Predecessor(o.cls.digest(), o.occurrence_id)


def summary(placement):
    """The complete observable result, for order-equivalence comparisons."""
    return (
        tuple((r.key, r.class_digest, r.measurement.occurrence_id,
               r.established.occurrence_id) for r in placement.counted),
        tuple(sorted(placement.placement.items())),
        placement.conflicts,
    )


def counted_percents(placement):
    return [(r.key[0], r.measurement.payload["used_percent"])
            for r in placement.counted]


def assert_order_free(occurrences):
    """P1: the same set in every arrival order gives one result."""
    results = {summary(K.place(DOMAIN, list(p)))
               for p in itertools.permutations(occurrences)}
    assert len(results) == 1, (
        f"placement depends on arrival order: {len(results)} distinct results")
    return K.place(DOMAIN, occurrences)


# --------------------------------------------------------------------------
# reading class, rank, digests
# --------------------------------------------------------------------------

def test_reading_class_snaps_window_and_canonicalizes_instants():
    """A jittered 10081-minute window or a `Z` spelling must not mint a second
    class for one physical reading, or one reading is counted twice."""
    a = K.reading_class(payload(10, minutes=10080,
                                captured="2026-07-15T10:00:00Z"))
    jitter_limit = LIMIT.replace("10080", "10081")
    b = K.reading_class(payload(10, minutes=10081, limit=jitter_limit,
                                captured="2026-07-15T10:00:00+00:00"))
    assert a.digest() == b.digest()
    assert a.instant_digest() == K.reading_class(payload(11)).instant_digest()
    assert a.digest() != K.reading_class(payload(11)).digest()


def test_rank_orders_kind_then_coordinate():
    """R11: two `obs` at one natural key rank by journal coordinate, so the
    earlier journaled reading is counted and the later one is flagged."""
    early = occ("obs", 10, 14, coord=("observations-2026-07.jsonl", 5))
    late = occ("obs", 10, 15, coord=("observations-2026-08.jsonl", 1))
    legacy = occ("legacy", 10, 16)
    cache_only = occ("cacheOnly", 10, 17)
    ranked = sorted([cache_only, late, legacy, early], key=K.occurrence_rank)
    assert ranked == [early, late, legacy, cache_only]
    placed = assert_order_free([late, early])
    assert counted_percents(placed) == [(10, 14.0)]
    assert placed.placement[late.occurrence_id] == "conflict"
    assert placed.conflicts == ((late.key, late.cls.digest()),)


# --------------------------------------------------------------------------
# order-free placement over the spec 7 fixtures, from three starting states
# --------------------------------------------------------------------------

def _fixtures():
    obs14 = occ("obs", 10, 14)
    t13 = occ("transition", 10, 13, pred=pred_of(obs14))
    a10, b10, b20 = occ("obs", 10, 10), occ("evidence", 10, 11), occ("obs", 20, 11)
    twin_a, twin_b = occ("obs", 180, 42), occ("obs", 241, 42)
    sd1_a, sd1_b = (occ("obs", 30, 5, captured="2026-07-15T09:00:00+00:00"),
                    occ("cacheOnly", 30, 6, captured="2026-07-15T09:30:00+00:00"))
    return {
        "correction": [obs14, t13],
        "independent": [a10, b10, b20],
        "alias": [twin_a, twin_b],
        "sd1": [sd1_a, sd1_b],
    }


@pytest.mark.parametrize("name", ["correction", "independent", "alias", "sd1"])
@pytest.mark.parametrize("start", ["plain", "duplicated", "legacy"])
def test_placement_is_order_free_from_each_starting_state(name, start):
    """P1: walk-first, replay-first, recovery and upgrade apply the same
    occurrence set in different orders; any order dependence makes two routes
    store different quota history for one journal."""
    occurrences = list(_fixtures()[name])
    if start == "duplicated":
        # Both duplicates as `obs` (the pre-upgrade double shape).
        first = occurrences[0]
        occurrences.append(occ("obs", first.key[0] + 1000,
                               first.payload["used_percent"]))
    elif start == "legacy":
        occurrences.append(occ("legacy", 5, 1))
    occurrences = occurrences[:6]
    placed = assert_order_free(occurrences)
    digests = [r.class_digest for r in placed.counted]
    assert len(digests) == len(set(digests)), "P2: a class counted twice"


# --------------------------------------------------------------------------
# transitions
# --------------------------------------------------------------------------

def test_13_14_correction_counts_the_raw_measurement_once():
    """#973's case: the journal holds 14% and a certified complete raw read
    shows 13% at the same key. Without the transition the cache keeps 14%;
    with it, exactly one 13% row, owned by the established observation."""
    obs14 = occ("obs", 10, 14)
    t13 = occ("transition", 10, 13, pred=pred_of(obs14))
    placed = assert_order_free([obs14, t13])
    assert counted_percents(placed) == [(10, 13.0)]
    (reading,) = placed.counted
    assert reading.measurement is t13 or reading.measurement == t13
    assert reading.established == obs14
    assert placed.placement[obs14.occurrence_id] == "superseded"
    assert placed.placement[t13.occurrence_id] == "counted"
    assert placed.conflicts == ()


def test_chain_reconstructs_each_prefix_in_journal_order():
    """Q18: a chain 14->13->12->14->13 must replay to its latest verified
    generation; reconstructing every prefix gives 13, 12, 14, 13 in turn."""
    obs = occ("obs", 10, 14)
    chain, prior, expected = [], obs, []
    for percent in (13, 12, 14, 13):
        t = occ("transition", 10, percent, pred=pred_of(prior))
        chain.append(t)
        prior = t
        placed = K.place(DOMAIN, [obs, *chain])
        expected.append(counted_percents(placed)[0][1])
    assert expected == [13.0, 12.0, 14.0, 13.0]
    assert_order_free([obs, *chain[:4]])


def test_stale_predecessor_is_not_applied():
    """A transition naming a winner that is no longer current must not apply,
    or a correction recorded against an outdated fold overwrites a later one."""
    obs = occ("obs", 10, 14)
    t13 = occ("transition", 10, 13, pred=pred_of(obs))
    stale = occ("transition", 10, 12, pred=pred_of(obs))  # names obs, not t13
    placed = assert_order_free([obs, t13, stale])
    assert counted_percents(placed) == [(10, 13.0)]
    assert placed.placement[stale.occurrence_id] == "conflict"


def test_uncertified_transition_keeps_the_journal_value():
    """An incomplete or non-unique raw read is never proof: the journal value
    stays counted and the disputed reading is flagged, not substituted."""
    obs = occ("obs", 10, 14)
    t = occ("transition", 10, 13, pred=pred_of(obs),
            cert=K.RawCertificate(complete=False, unique=True, reason="torn"))
    placed = assert_order_free([obs, t])
    assert counted_percents(placed) == [(10, 14.0)]
    assert placed.conflicts == ((t.key, t.cls.digest()),)


def test_independent_support_counts_both_readings():
    """Q19: a reading that loses at one key but owns a later key is counted
    there; evidence of it at the losing key is not a conflict."""
    a10 = occ("obs", 10, 10)
    b_ev = occ("evidence", 10, 20)
    b20 = occ("obs", 20, 20)
    placed = assert_order_free([a10, b_ev, b20])
    assert counted_percents(placed) == [(10, 10.0), (20, 20.0)]
    assert placed.conflicts == ()
    assert placed.placement[b_ev.occurrence_id] == "evidence"


@pytest.mark.parametrize("k_first", [True, False])
def test_contradiction_after_a_correction(k_first):
    """Q21: an A->B correction at K, then a complete generation showing A at Y.
    The match fails because A now has an occurrence outside K; the sweep must
    keep A counted once and either flag B (K < Y) or count B at K (Y < K)."""
    k, y = (10, 30) if k_first else (30, 10)
    obs_a = occ("obs", k, 40)
    t_b = occ("transition", k, 39, pred=pred_of(obs_a))
    obs_a_y = occ("obs", y, 40)
    placed = assert_order_free([obs_a, t_b, obs_a_y])
    if k_first:
        assert counted_percents(placed) == [(k, 40.0)]
        assert placed.conflicts == ((t_b.key, t_b.cls.digest()),)
    else:
        assert counted_percents(placed) == [(y, 40.0), (k, 39.0)]
        assert placed.conflicts == ()


def test_sd1_co_occupancy_flags_the_second_reading():
    """SD1: two distinct readings only at one key and no transition: the
    first-ranked is counted, the other preserved and flagged, never counted."""
    a = occ("obs", 30, 5, captured="2026-07-15T09:00:00+00:00")
    b = occ("cacheOnly", 30, 6, captured="2026-07-15T09:30:00+00:00")
    placed = assert_order_free([a, b])
    assert counted_percents(placed) == [(30, 5.0)]
    assert placed.conflicts == ((b.key, b.cls.digest()),)


def test_drift_alias_counts_one_reading_at_its_minimum_key():
    """The live double shape: one reading journaled at offsets 180 and 241 is
    one physical reading; counting both doubles that identity's history."""
    a, b = occ("obs", 180, 42), occ("obs", 241, 42)
    placed = assert_order_free([a, b])
    assert counted_percents(placed) == [(180, 42.0)]
    assert placed.placement[b.occurrence_id] == "alias"


# --------------------------------------------------------------------------
# the walk's decision table (spec 5.6)
# --------------------------------------------------------------------------

def _decide(occurrences, offset, percent, *, cert=CERT, key_free=None, **kw):
    fold = K.place(DOMAIN, occurrences)
    p = payload(percent, offset=offset, **kw)
    key = (offset, p["logical_limit_key"])
    if key_free is None:
        key_free = fold.counted_at(key) is None
    return K.walk_decision(fold, occurrences, key, K.reading_class(p), cert,
                           key_free=key_free)


def test_walk_decision_rows():
    """Each row of the walk table: a wrong row appends records that change
    counting (a duplicate, a lost correction) or grows the journal on every
    re-read."""
    obs14 = occ("obs", 10, 14)
    # c is counted at K: skip.
    assert _decide([obs14], 10, 14).action is K.WalkAction.SKIP
    # c unknown, K free: obs.
    assert _decide([obs14], 20, 15).action is K.WalkAction.APPEND_OBS
    # c unknown, K occupied, certified match: transition naming the winner.
    d = _decide([obs14], 10, 13)
    assert d.action is K.WalkAction.APPEND_TRANSITION
    assert d.predecessor == pred_of(obs14)
    # ... uncertified: evidence.
    assert _decide([obs14], 10, 13, cert=K.RawCertificate(False, True, "torn")
                   ).action is K.WalkAction.APPEND_EVIDENCE
    # ... a changed capture instant is never a correction: evidence.
    assert _decide([obs14], 10, 13, captured="2026-07-15T11:00:00+00:00"
                   ).action is K.WalkAction.APPEND_EVIDENCE
    # c counted at another key, including a smaller raw position: skip.
    assert _decide([occ("obs", 241, 42)], 180, 42).action is K.WalkAction.SKIP
    # c has an occurrence at K but is not the winner: a certified return.
    t13 = occ("transition", 10, 13, pred=pred_of(obs14))
    d = _decide([obs14, t13], 10, 14)
    assert d.action is K.WalkAction.APPEND_TRANSITION
    assert d.predecessor == pred_of(t13)
    ret = occ("transition", 10, 14, pred=pred_of(t13))
    assert _decide([obs14, t13, ret], 10, 13, key_free=False).action is (
        K.WalkAction.APPEND_TRANSITION)
    # ... the same return already journaled: skip (bounded growth).
    assert _decide([obs14, t13, ret], 10, 14).action is K.WalkAction.SKIP
    # c known in D but counted nowhere: retain its position.
    b = occ("cacheOnly", 30, 6, captured="2026-07-15T09:30:00+00:00")
    a = occ("obs", 30, 5, captured="2026-07-15T09:00:00+00:00")
    assert _decide([a, b], 40, 6, captured="2026-07-15T09:30:00+00:00"
                   ).action is K.WalkAction.APPEND_OBS
    # ... and at its own key, where another class wins: a certified read
    # records it against the winner once; an uncertified one skips.
    d = _decide([a, b], 30, 6, captured="2026-07-15T09:30:00+00:00",
                key_free=False)
    assert d.action is K.WalkAction.APPEND_TRANSITION
    assert d.predecessor == pred_of(a)
    assert _decide([a, b], 30, 6, captured="2026-07-15T09:30:00+00:00",
                   key_free=False, cert=K.RawCertificate(False, True, "torn")
                   ).action is K.WalkAction.SKIP


# --------------------------------------------------------------------------
# content id, domain, earliest affected key, certificate
# --------------------------------------------------------------------------

def test_occurrence_content_id_is_semantic():
    """Q24: a re-read, a reset or unrelated growth must re-emit an identical
    record (journal dedupe absorbs it), while a genuine return with a new
    predecessor must be a new record; otherwise the journal grows unboundedly
    or a return is lost."""
    base = {"kind": "codex_quota_occurrence", "version": 1,
            "occurrence": "transition", "domain": DOMAIN,
            "source_root_key": "root-a", "source_path": "/p", "line_offset": 10,
            "logical_limit_key": LIMIT, "quota": payload(13),
            "certificate": {"complete": True, "unique": True,
                            "fingerprint": "f1"},
            "predecessor": {"class_digest": "a", "record_id": "o:1"},
            "at": "2026-07-15T10:00:00Z"}
    same = dict(base, at="2026-12-01T00:00:00Z",
                certificate={"complete": True, "unique": True,
                             "fingerprint": "f2"}, fingerprint="zz")
    assert K.occurrence_content_id(base) == K.occurrence_content_id(same)
    moved = dict(base, predecessor={"class_digest": "b", "record_id": "o:2"})
    assert K.occurrence_content_id(base) != K.occurrence_content_id(moved)


def test_domain_for_maps_only_a_given_dated_counterpart():
    """Q27: an archive-spelled identity joins its exact dated counterpart's
    domain; any other identity stays its own, and roots never merge."""
    archive = "/h/archived_sessions/rollout-2026-07-20T10-00-00-x.jsonl"
    dated = "/h/sessions/2026/07/20/rollout-2026-07-20T10-00-00-x.jsonl"
    assert K.domain_for("r", archive, dated_counterpart=dated) == K.domain_for(
        "r", dated, dated_counterpart=None)
    assert K.domain_for("r", archive, dated_counterpart=None) != K.domain_for(
        "r", dated, dated_counterpart=None)
    assert K.domain_for("r2", dated, dated_counterpart=None) != K.domain_for(
        "r", dated, dated_counterpart=None)


def test_earliest_affected_key():
    """Spec 5.7: the constant-work fast path must cover only arrivals that
    cannot change another key's assignment; returning `None` wrongly would
    leave a stale counted row after a transition or a contested arrival."""
    obs14 = occ("obs", 10, 14)
    prior = K.place(DOMAIN, [obs14])
    fresh = occ("obs", 20, 50, captured="2026-07-15T12:00:00+00:00")
    assert K.earliest_affected_key(prior, [fresh], [obs14]) is None
    alias = occ("obs", 40, 14)
    assert K.earliest_affected_key(prior, [alias], [obs14]) is None
    t13 = occ("transition", 10, 13, pred=pred_of(obs14))
    assert K.earliest_affected_key(prior, [t13], [obs14]) == obs14.key
    smaller = occ("obs", 5, 14)  # the counted class at a smaller key
    assert K.earliest_affected_key(prior, [smaller], [obs14]) == smaller.key
    contested = occ("evidence", 10, 60, captured="2026-07-15T13:00:00+00:00")
    assert K.earliest_affected_key(prior, [contested], [obs14]) == obs14.key
    # A new class that only shares obs14's instant key stays constant work:
    # without a transition on that instant no match reads the group.
    twin = occ("obs", 20, 15)
    assert twin.cls.instant_digest() == obs14.cls.instant_digest()
    assert K.earliest_affected_key(prior, [twin], [obs14]) is None
    assert K.earliest_affected_key(prior, [twin], [obs14, t13]) == obs14.key


def test_certificate_for_requires_one_instant_and_one_class():
    """`unique` must fail when the generation repeats the instant key, or a
    position that defeats a correction's uniqueness would be overwritten."""
    cls = K.reading_class(payload(13))
    gen = K.GenerationCertificate(
        complete=True, reason=None,
        instant_counts={cls.instant_digest(): 1}, class_counts={cls.digest(): 1})
    assert K.certificate_for(gen, cls) == K.RawCertificate(True, True, None)
    twice = K.GenerationCertificate(
        complete=True, reason=None,
        instant_counts={cls.instant_digest(): 2}, class_counts={cls.digest(): 1})
    assert K.certificate_for(twice, cls).unique is False
    torn = K.GenerationCertificate(False, "tornTail", gen.instant_counts,
                                   gen.class_counts)
    assert K.certificate_for(torn, cls).complete is False


_COMPLETE_READ = dict(from_byte_zero=True, decoder_reached_eof=True,
                      decoded_len=500, last_line_end=500, malformed_lines=0,
                      rejected=(), container_unchanged=True)


@pytest.mark.parametrize("change, reason", [
    ({}, None),
    ({"from_byte_zero": False}, "notFromZero"),
    ({"decoder_reached_eof": False}, "notEof"),
    ({"last_line_end": 480}, "tornTail"),
    ({"malformed_lines": 1}, "malformedLine"),
    ({"rejected": ("candidate",)}, "rejectedCandidate"),
    ({"container_unchanged": False}, "containerChanged"),
])
def test_generation_certificate_is_complete_only_for_a_whole_read(change,
                                                                  reason):
    """Detects (accuracy): a correction certified by a read that cannot prove
    it saw the whole generation -- a tail or resumed read, a budget stop, a
    torn last line, a malformed line, a rejected quota candidate, or a
    container that changed before the commit (spec 5.5). Any one of them
    must leave the generation incomplete and name why."""
    a, b = K.reading_class(payload(13)), K.reading_class(payload(14, offset=9))
    gen = K.codex_generation_certificate(
        **dict(_COMPLETE_READ, **change), readings=[a, b, a])
    assert (gen.complete, gen.reason) == (reason is None, reason)
    assert gen.instant_counts[a.instant_digest()] == 3  # a and b share it
    assert gen.class_counts == {a.digest(): 2, b.digest(): 1}
