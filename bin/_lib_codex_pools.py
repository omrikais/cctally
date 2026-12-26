"""Codex quota-pool classification (#373).

A pure leaf module: stdlib only, no cctally imports. It lives apart from
``_lib_quota.py`` so ``_lib_jsonl`` need not import the quota kernel (and
``_lib_accounts`` through it) merely to classify a pool label, and so module
load order in ``bin/cctally`` is unaffected.

Spec: docs/superpowers/specs/2026-07-25-373-codex-foreign-pool-phantom-week.md
"""
from __future__ import annotations

import datetime as dt
import json


def codex_model_scoped_quota_pool(model: object) -> str | None:
    """Return the native model pool when Codex documents it as separate.

    GPT Codex Spark runs against its own allowance and does not consume the
    standard Codex quota.  Accepts either the sticky rollout model or the
    native ``limit_name``; both spell the pool the same way once normalized.
    """
    if not isinstance(model, str):
        return None
    normalized = model.strip().lower()
    return normalized if "-codex-spark" in normalized else None


def is_model_scoped_codex_quota(logical_limit_key: object, limit_name: object) -> bool:
    """Whether a window sits outside account-level standard quota.

    Two INDEPENDENT axes -- an unparseable key leaves the first unknown but
    must still let the second fire.  ``limit_id`` is deliberately not an axis:
    treating an unknown id as non-standard would demote the real account quota
    the moment the provider renamed it (#373 spec §6 Q1).
    """
    if _key_has_model_pool(logical_limit_key):
        return True
    return codex_model_scoped_quota_pool(limit_name) is not None


def codex_key_model_pool(logical_limit_key: object) -> str | None:
    """Return the ``modelPool`` an interpreted quota key names, else ``None``.

    The name axis of the same classification ``is_model_scoped_codex_quota``
    answers as a boolean.  Callers that need to PRESENT the pool (#620 S1's
    alert scope) read it here rather than parsing the key themselves, so pool
    classification keeps exactly one home.
    """
    if not isinstance(logical_limit_key, str):
        return None
    try:
        payload = json.loads(logical_limit_key)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    pool = payload.get("modelPool")
    if not isinstance(pool, str) or not pool.strip():
        return None
    return pool.strip().lower()


def codex_quota_row_pool(
    logical_limit_key: object, limit_name: object,
) -> str | None:
    """The model pool one quota window belongs to, ``None`` for the account's.

    The name behind ``is_model_scoped_codex_quota``: the key's own ``modelPool``
    first, else the pool its provider label names (#1074).
    """
    return (codex_key_model_pool(logical_limit_key)
            or codex_model_scoped_quota_pool(limit_name))


_ELECTION_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def codex_five_hour_election_key(
    logical_limit_key: object, limit_name: object,
    current_percent: float | None, last_observed_at: dt.datetime | None,
) -> tuple:
    """Rank one limit among those sharing a physical 5-hour window (#1074).

    The representative is ``min(members, key=...)`` over the members in read
    order, which keeps the first on a tie. An account-level limit always
    outranks a model pool. Among account-level limits the highest percentage
    wins, as the account card shows. Among a pool's spellings the NEWEST
    reading wins, then the highest percentage: a limit can fall inside one
    window, so an older spelling must not outrank the pool's newer reading.
    ``last_observed_at`` is when the current value was first read: a repeat
    does not renew it, because a session that has not refreshed repeats an old
    value. An absent percentage or time ranks last.
    """
    by_percent = (current_percent is None, -float(current_percent or 0.0))
    if codex_quota_row_pool(logical_limit_key, limit_name) is None:
        return (0, *by_percent)
    if last_observed_at is None:
        return (1, True, 0, *by_percent)
    age = (_ELECTION_EPOCH - last_observed_at) // dt.timedelta(microseconds=1)
    return (1, False, age, *by_percent)


def _key_has_model_pool(logical_limit_key: object) -> bool:
    return codex_key_model_pool(logical_limit_key) is not None


def codex_history_is_model_scoped(history, *, baseline=None) -> bool:
    """Classify one QuotaHistory, reading the label from an AUTHORITATIVE
    observation rather than from ``history.identity``.

    ``build_history`` groups by identity equality and ``limit_id``/``limit_name``
    are ``compare=False``, so ``history.identity`` retains whichever label was
    seen FIRST.  The authority is the baseline observation when the caller has
    one, else the latest physical observation.

    ``history.identity`` is NEVER consulted for the label, not even as a
    last-resort widening when the authority is unlabelled (#373 spec §7.1).
    The retained identity is an artefact of iteration order, so reading it
    would make the same two observations classify differently depending on the
    order they arrived in — nondeterminism, not a safety net.  Unlabelled
    evidence therefore fails closed to ``False`` (standard quota), a direction
    that can only keep a window in the account cycle and never demote a real
    one out of it.
    """
    identity = getattr(history, "identity", None)
    if _key_has_model_pool(getattr(identity, "logical_limit_key", None)):
        return True
    authority = baseline
    if authority is None:
        physical = getattr(history, "physical_observations", ()) or ()
        if physical:
            authority = max(physical, key=lambda o: o.captured_at)
    label = getattr(getattr(authority, "identity", None), "limit_name", None)
    return codex_model_scoped_quota_pool(label) is not None
