"""Pure Antigravity quota kernel: normalization, applicability, receipts and
the compact status line (#1145 S2 spec §6.1, §6.2, §6.3).

Every reader classifies through this module: the status-line receiver, the
worker, the journal validator and fold, and the read model. It is pure and
stdlib-only, and never imports ``sqlite3``, ``bin/cctally`` or a ``_cctally_*``
module, because the receiver imports it (spec §6.1).

A receipt (spec §6.3) is a self-verifying JSON object::

    {"v": 1, "receipt_id": "agq1-<32 hex>", "registration_id", "nonce",
     "captured_at": "YYYY-MM-DDTHH:MM:SS.mmmZ", "profile_key", "account_key",
     "plan", "agy_version", "alert_gates", "alert_rules", "frame_state",
     "buckets": {<id>: {"state", "reason"?, "used_percent"?, "reset_raw"?,
                        "reset_utc"?}},
     "diagnostics": {"unknown_buckets"}}

``receipt_id`` is ``"agq1-" + sha256(canonical(body))[:32]`` over the receipt
without ``receipt_id``; canonical means sorted keys, no whitespace and floats
in ``repr``. Any holder recomputes it, so a receipt is either an exact
duplicate or invalid.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Mapping

# ── tables (§6.2, §3 P3) ──────────────────────────────────────────────────

#: Bucket ID → (pool, nominal window minutes).
BUCKETS: "Mapping[str, tuple[str, int]]" = {
    "gemini-5h": ("gemini", 300),
    "gemini-weekly": ("gemini", 10080),
    "3p-5h": ("third-party", 300),
    "3p-weekly": ("third-party", 10080),
}
BUCKET_IDS = tuple(BUCKETS)
#: Sibling 5-hour bucket for each weekly bucket (same pool, same frame).
SIBLING_5H_BUCKET: "Mapping[str, str]" = {
    "gemini-weekly": "gemini-5h",
    "3p-weekly": "3p-5h",
}
POOLS = ("gemini", "third-party")
POOL_LABELS = {"gemini": "Gemini", "third-party": "Third-party"}
WINDOW_LABELS = {300: "5h", 10080: "weekly"}
COMPACT_WINDOW_LABELS = {300: "5h", 10080: "wk"}
#: Freshness bounds: 30 minutes for 5h buckets, 60 minutes for weekly (§6.2).
STALE_AFTER_SECONDS = {300: 1800, 10080: 3600}

STATE_USABLE = "usable"
STATE_UNUSABLE = "unusable"
STATE_DISABLED = "disabled"
STATE_ABSENT = "absent"
BUCKET_STATES = (STATE_USABLE, STATE_UNUSABLE, STATE_DISABLED, STATE_ABSENT)
#: The distinct unusable reasons (§6.2 precedence rules 1 and 4–7).
REASONS = ("malformed_bucket", "malformed_reset", "malformed_fraction", "amount_only")
NOT_APPLICABLE = "not_applicable"

PLANS = ("free", "plus", "pro", "other", "unknown")
_NAMED_PLANS = ("free", "plus", "pro")
#: Plans with no 5-hour window: an absent or unusable 5h bucket is
#: ``not_applicable`` under them (a usable reading still wins).
NO_5H_PLANS = ("free", "plus")
FRAME_STATES = ("ok", "no_quota", "malformed")
ALERT_GATES = ("on", "off")
RULES_INVALID = "invalid"
ALERT_RULES_MAX_BYTES = 4096
_ALERT_RULE_KEYS = ("enabled", "actual_thresholds", "projected_thresholds")

RECEIPT_VERSION = 1
RECEIPT_ID_PREFIX = "agq1-"
UNATTRIBUTED = "unattributed"
EMAIL_MAX_CHARS = 320
SLOT_SECONDS = 15
FALLBACK_LINE = "cctally · Antigravity quota unavailable"

_RESET_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?Z", re.ASCII)
_VERSION_RE = re.compile(r"[0-9][0-9A-Za-z.+-]{0,31}", re.ASCII)
_CAPTURED_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", re.ASCII)
_HEX32_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
_RECEIPT_ID_RE = re.compile(r"agq1-[0-9a-f]{32}", re.ASCII)
#: Registration IDs are minted by setup (§6.13); this is their accepted shape.
REGISTRATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", re.ASCII)

#: The largest ``remaining_fraction`` read as a full meter: Google reported
#: 1.00196 just after a credit (#1253). Anything above it is malformed.
_MAX_REMAINING_FRACTION = 1.01

_RESET_BEFORE = dt.timedelta(days=1)
_RESET_AFTER = dt.timedelta(days=30)
_UTC = dt.timezone.utc


# ── per-bucket classification (§6.2) ──────────────────────────────────────

@dataclass(frozen=True)
class BucketReading:
    """One bucket of one frame. ``reason`` is set only for ``unusable``;
    ``used_percent``, ``reset_raw`` and ``reset_utc`` only for ``usable``.
    ``reset_utc`` is the normalized reset, UTC with milliseconds."""
    state: str
    reason: "str | None" = None
    used_percent: "float | None" = None
    reset_raw: "str | None" = None
    reset_utc: "str | None" = None


ABSENT = BucketReading(STATE_ABSENT)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid_fraction(value) -> bool:
    return (_is_number(value) and math.isfinite(value)
            and 0 <= value <= _MAX_REMAINING_FRACTION)


def format_utc_ms(when: dt.datetime) -> str:
    """``YYYY-MM-DDTHH:MM:SS.mmmZ``, truncated to milliseconds."""
    when = when.astimezone(_UTC)
    return when.strftime("%Y-%m-%dT%H:%M:%S") + ".%03dZ" % (when.microsecond // 1000)


def parse_utc(text: str) -> "dt.datetime | None":
    """A strict ``…Z`` instant (at most nine fractional digits, kept to the
    microsecond), or None.

    The strict ASCII pattern, then ``datetime.fromisoformat`` over the same
    fields with ``+00:00`` and the fraction padded or truncated to six
    digits (amendment A1: ``strptime`` was a measured cost per timestamp).
    An impossible date or time is still rejected; hour 24, which some
    ``fromisoformat`` versions accept as the next midnight, is refused
    explicitly."""
    if not isinstance(text, str) or not _RESET_RE.fullmatch(text):
        return None
    if text[11:13] > "23":
        return None
    frac = text[20:-1] if len(text) > 20 else ""
    try:
        return dt.datetime.fromisoformat(
            text[:19] + "." + (frac + "000000")[:6] + "+00:00")
    except ValueError:
        return None


_EPOCH = dt.datetime(1970, 1, 1, tzinfo=_UTC)
_ONE_MS = dt.timedelta(milliseconds=1)


def instant_ms(text: str) -> "int | None":
    """A strict ``…Z`` instant as integer UTC milliseconds (truncated), or
    None: the reset geometry of the derived quota cache (amendment A1)."""
    when = parse_utc(text)
    if when is None:
        return None
    return (when - _EPOCH) // _ONE_MS


def ms_instant(ms: int) -> dt.datetime:
    """Integer UTC milliseconds as an aware instant."""
    return _EPOCH + dt.timedelta(milliseconds=int(ms))


def parse_reset(raw, captured_at: dt.datetime) -> "dt.datetime | None":
    """A valid reset (§6.2): the strict pattern, a real instant, and within
    [capture − 1 day, capture + 30 days] inclusive."""
    when = parse_utc(raw)
    if when is None:
        return None
    if captured_at - _RESET_BEFORE <= when <= captured_at + _RESET_AFTER:
        return when
    return None


def classify_bucket(raw, captured_at: dt.datetime) -> BucketReading:
    """The per-bucket precedence, first match wins (§6.2):

    1. not an object → ``malformed_bucket``;
    2. ``disabled: true`` → ``disabled``;
    3. a valid fraction and a valid reset → ``usable`` (an amount is ignored;
       a fraction is valid up to ``_MAX_REMAINING_FRACTION``, and one above 1
       counts as 1, so it is exactly 0% used);
    4. a valid fraction, the reset missing or invalid → ``malformed_reset``;
    5. a fraction present but invalid → ``malformed_fraction``;
    6. only an amount → ``amount_only``;
    7. anything else → ``malformed_bucket``.
    """
    if not isinstance(raw, dict):
        return BucketReading(STATE_UNUSABLE, "malformed_bucket")
    if raw.get("disabled") is True:
        return BucketReading(STATE_DISABLED)
    if "remaining_fraction" in raw:
        fraction = raw["remaining_fraction"]
        if not _valid_fraction(fraction):
            return BucketReading(STATE_UNUSABLE, "malformed_fraction")
        reset_raw = raw.get("reset_time")
        reset = parse_reset(reset_raw, captured_at)
        if reset is None:
            return BucketReading(STATE_UNUSABLE, "malformed_reset")
        used_percent = 100.0 * (1.0 - min(1.0, float(fraction)))
        return BucketReading(STATE_USABLE, None, used_percent,
                             reset_raw, format_utc_ms(reset))
    if "remaining_amount" in raw:
        return BucketReading(STATE_UNUSABLE, "amount_only")
    return BucketReading(STATE_UNUSABLE, "malformed_bucket")


# ── frames (§6.2) ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Frame:
    """One normalized payload. ``email`` is the normalized address, kept in
    memory only to derive the account key; it is never persisted.
    ``countdowns`` and ``terminal_width`` are render inputs only."""
    frame_state: str
    plan: str
    agy_version: "str | None"
    buckets: "Mapping[str, BucketReading]"
    unknown_buckets: int = 0
    countdowns: "Mapping[str, float]" = field(default_factory=dict)
    terminal_width: "int | None" = None
    email: "str | None" = field(default=None, repr=False)


class _DuplicateKey(ValueError):
    pass


def _no_duplicates(pairs):
    seen = set()
    for key, _value in pairs:
        if key in seen:
            raise _DuplicateKey(key)
        seen.add(key)
    return dict(pairs)


def _empty_frame(state: str) -> Frame:
    return Frame(frame_state=state, plan="unknown", agy_version=None,
                 buckets={b: ABSENT for b in BUCKET_IDS})


def normalize_plan(raw) -> str:
    """``plan_tier`` trimmed and case-folded to ``free``/``plus``/``pro``; any
    other value is ``other``, absence (or null) is ``unknown``."""
    if raw is None:
        return "unknown"
    if isinstance(raw, str):
        token = raw.strip().casefold()
        if token in _NAMED_PLANS:
            return token
    return "other"


def normalize_version(raw) -> "str | None":
    return raw if isinstance(raw, str) and _VERSION_RE.fullmatch(raw) else None


def normalize_email(raw) -> "str | None":
    """A string of at most 320 characters (after trimming) with exactly one
    ``@`` and non-empty parts, trimmed and case-folded with dots and plus tags
    kept (§6.3); otherwise None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > EMAIL_MAX_CHARS or text.count("@") != 1:
        return None
    local, domain = text.split("@")
    if not local or not domain:
        return None
    return text.casefold()


def _valid_countdown(value) -> "float | None":
    if _is_number(value) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def normalize_frame(payload_bytes: bytes, captured_at: dt.datetime) -> Frame:
    """Normalize one status-line payload (§6.2). ``frame_state`` is
    ``malformed`` for a payload that is not a JSON object or has a duplicate
    key anywhere, ``no_quota`` when all four buckets are absent, else ``ok``.
    No field other than the ones read here is ever looked at."""
    try:
        obj = json.loads(payload_bytes.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _empty_frame("malformed")
    if not isinstance(obj, dict):
        return _empty_frame("malformed")
    buckets = {b: ABSENT for b in BUCKET_IDS}
    countdowns: "dict[str, float]" = {}
    unknown = 0
    quota = obj.get("quota")
    if isinstance(quota, dict):
        for key, raw in quota.items():
            if key not in BUCKETS:
                unknown += 1
                continue
            buckets[key] = classify_bucket(raw, captured_at)
            if isinstance(raw, dict):
                countdown = _valid_countdown(raw.get("reset_in_seconds"))
                if countdown is not None:
                    countdowns[key] = countdown
    width = obj.get("terminal_width")
    if not (isinstance(width, int) and not isinstance(width, bool) and width > 0):
        width = None
    state = "ok" if any(r.state != STATE_ABSENT for r in buckets.values()) else "no_quota"
    return Frame(frame_state=state, plan=normalize_plan(obj.get("plan_tier")),
                 agy_version=normalize_version(obj.get("version")), buckets=buckets,
                 unknown_buckets=unknown, countdowns=countdowns, terminal_width=width,
                 email=normalize_email(obj.get("email")))


_LOGIN_STATUS_RE = re.compile(r"Signed\s+in\s+as\s+(\S+)", re.IGNORECASE)


def parse_login_status_email(payload_bytes: bytes) -> "str | None":
    """Extract and normalize the account email from ``agy login --status``
    output (e.g. ``Signed in as user@example.com (Google OAuth).``)."""
    try:
        text = payload_bytes.decode("utf-8", errors="replace")
    except Exception:
        return None
    match = _LOGIN_STATUS_RE.search(text)
    if not match:
        return None
    token = match.group(1).strip(".,;:()<>\"'")
    return normalize_email(token)


def normalize_usage_json(payload_bytes: bytes, captured_at: dt.datetime, *,
                         email: "str | None" = None,
                         agy_version: "str | None" = None) -> Frame:
    """Normalize one ``agy usage --json`` response into a ``Frame``.

    Reads ``command.data.groups[].buckets[]`` through the same
    ``classify_bucket`` rules as ``normalize_frame``. Returns a ``malformed``
    frame if the JSON is invalid, not an object, or reports a non-SUCCESS
    status. ``email`` (from ``agy login --status``) is normalized in memory
    only and never persisted raw.
    """
    try:
        obj = json.loads(payload_bytes.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _empty_frame("malformed")
    if not isinstance(obj, dict):
        return _empty_frame("malformed")
    status = obj.get("status")
    if status is not None and status != "SUCCESS":
        return _empty_frame("malformed")
    command = obj.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return _empty_frame("malformed")
    buckets = {b: ABSENT for b in BUCKET_IDS}
    unknown = 0
    for group in groups:
        if not isinstance(group, dict):
            continue
        raw_buckets = group.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        for raw in raw_buckets:
            if not isinstance(raw, dict):
                unknown += 1
                continue
            key = raw.get("id")
            if not isinstance(key, str) or key not in BUCKETS:
                unknown += 1
                continue
            buckets[key] = classify_bucket(raw, captured_at)
    state = "ok" if any(r.state != STATE_ABSENT for r in buckets.values()) else "no_quota"
    return Frame(frame_state=state, plan="unknown",
                 agy_version=normalize_version(agy_version), buckets=buckets,
                 unknown_buckets=unknown, countdowns={}, terminal_width=None,
                 email=normalize_email(email))


def applicability(frame: Frame, bucket_id: str) -> str:
    """The bucket's current state in this frame (§6.2): ``usable``; for a 5h
    bucket under Free or Plus with no usable reading, ``not_applicable``;
    otherwise its unusable reason, ``disabled`` or ``absent``."""
    reading = frame.buckets.get(bucket_id, ABSENT)
    if reading.state == STATE_USABLE:
        return STATE_USABLE
    if BUCKETS[bucket_id][1] == 300 and frame.plan in NO_5H_PLANS:
        return NOT_APPLICABLE
    if reading.state == STATE_UNUSABLE:
        return reading.reason or "malformed_bucket"
    return reading.state


def stale_after_seconds(window_minutes: int) -> int:
    return STALE_AFTER_SECONDS[window_minutes]


# ── alert gates and rules (§6.3) ──────────────────────────────────────────

def _quota_block(config_obj):
    if not isinstance(config_obj, dict):
        return None
    alerts = config_obj.get("alerts")
    if not isinstance(alerts, dict) or alerts.get("enabled") is not True:
        return None
    quota = alerts.get("quota")
    if not isinstance(quota, dict) or quota.get("enabled") is not True:
        return None
    return quota


def alert_gates(config_obj) -> str:
    """``on`` when ``alerts.enabled`` and ``alerts.quota.enabled`` are both
    literally ``true``; otherwise (an unreadable config included) ``off``."""
    return "on" if _quota_block(config_obj) is not None else "off"


def extract_alert_rules(config_obj):
    """The Antigravity-relevant part of ``alerts.quota`` (§6.3): its
    ``enabled``, ``actual_thresholds`` and ``projected_thresholds`` values plus
    the ``rules`` entries whose ``source`` is ``antigravity``. None when the
    gates are off; ``"invalid"`` when the canonical part exceeds 4 KiB or is
    not encodable. Values are copied, never validated here (the worker
    validates with the config loader at settlement)."""
    quota = _quota_block(config_obj)
    if quota is None:
        return None
    part = {key: quota[key] for key in _ALERT_RULE_KEYS if key in quota}
    if "rules" in quota:
        rules = quota["rules"]
        if isinstance(rules, list):
            rules = [r for r in rules
                     if isinstance(r, dict) and r.get("source") == "antigravity"]
        part["rules"] = rules
    try:
        size = len(canonical_bytes(part))
    except (TypeError, ValueError, RecursionError):
        return RULES_INVALID
    return part if size <= ALERT_RULES_MAX_BYTES else RULES_INVALID


# ── receipts (§6.3) ───────────────────────────────────────────────────────

def canonical_bytes(obj) -> bytes:
    """Sorted keys, no whitespace, floats in ``repr``, ASCII."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def profile_key(cli_root_realpath: str) -> str:
    """The Antigravity-qualified opaque key of the CLI root's realpath (Q2):
    domain-separated so it never equals another provider's root key."""
    digest = hashlib.sha256(b"cctally-antigravity-quota-profile-v1\0"
                            + cli_root_realpath.encode("utf-8", "surrogateescape"))
    return digest.hexdigest()[:32]


def _bucket_body(reading: BucketReading) -> dict:
    body = {"state": reading.state}
    if reading.state == STATE_UNUSABLE:
        body["reason"] = reading.reason
    elif reading.state == STATE_USABLE:
        body["used_percent"] = reading.used_percent
        body["reset_raw"] = reading.reset_raw
        body["reset_utc"] = reading.reset_utc
    return body


def receipt_id(body: dict) -> str:
    """``"agq1-" + sha256(canonical(body without receipt_id))[:32]``."""
    sealed = {k: v for k, v in body.items() if k != "receipt_id"}
    return RECEIPT_ID_PREFIX + hashlib.sha256(canonical_bytes(sealed)).hexdigest()[:32]


def build_receipt(frame: Frame, *, registration_id: str, profile_key: str,
                  account_key: str, alert_gates: str, alert_rules,
                  captured_at: dt.datetime, nonce: str) -> dict:
    """The receipt for one frame (§6.3). ``alert_rules`` is recorded only
    while the gates are ``on``."""
    body = {
        "v": RECEIPT_VERSION,
        "registration_id": registration_id,
        "nonce": nonce,
        "captured_at": format_utc_ms(captured_at),
        "profile_key": profile_key,
        "account_key": account_key,
        "plan": frame.plan,
        "agy_version": frame.agy_version,
        "alert_gates": alert_gates,
        "alert_rules": alert_rules if alert_gates == "on" else None,
        "frame_state": frame.frame_state,
        "buckets": {b: _bucket_body(frame.buckets.get(b, ABSENT)) for b in BUCKET_IDS},
        "diagnostics": {"unknown_buckets": frame.unknown_buckets},
    }
    body["receipt_id"] = receipt_id(body)
    return body


_RECEIPT_KEYS = frozenset((
    "v", "receipt_id", "registration_id", "nonce", "captured_at", "profile_key",
    "account_key", "plan", "agy_version", "alert_gates", "alert_rules",
    "frame_state", "buckets", "diagnostics"))
_USABLE_KEYS = frozenset(("state", "used_percent", "reset_raw", "reset_utc"))


def _valid_bucket(body, captured_at: dt.datetime) -> bool:
    if not isinstance(body, dict):
        return False
    state = body.get("state")
    if state == STATE_USABLE:
        used = body.get("used_percent")
        if not (set(body) == _USABLE_KEYS and _is_number(used) and math.isfinite(used)
                and 0 <= used <= 100):
            return False
        reset = parse_reset(body.get("reset_raw"), captured_at)
        return reset is not None and body.get("reset_utc") == format_utc_ms(reset)
    if state == STATE_UNUSABLE:
        return set(body) == {"state", "reason"} and body.get("reason") in REASONS
    if state in (STATE_DISABLED, STATE_ABSENT):
        return set(body) == {"state"}
    return False


def _valid_rules(gates, rules) -> bool:
    if gates == "off":
        return rules is None
    if rules == RULES_INVALID:
        return True
    if not isinstance(rules, dict) or not set(rules) <= set(_ALERT_RULE_KEYS) | {"rules"}:
        return False
    try:
        return len(canonical_bytes(rules)) <= ALERT_RULES_MAX_BYTES
    except (TypeError, ValueError, RecursionError):
        return False


def validate_receipt(obj) -> bool:
    """The receipt schema (§6.3) and its self-ID. Never raises."""
    try:
        return _validate_receipt(obj)
    except Exception:
        return False


def _validate_receipt(obj) -> bool:
    if not isinstance(obj, dict) or set(obj) != _RECEIPT_KEYS:
        return False
    if obj["v"] != RECEIPT_VERSION or isinstance(obj["v"], bool):
        return False
    if not (isinstance(obj["receipt_id"], str) and _RECEIPT_ID_RE.fullmatch(obj["receipt_id"])):
        return False
    registration = obj["registration_id"]
    if not (isinstance(registration, str) and REGISTRATION_RE.fullmatch(registration)):
        return False
    if not (isinstance(obj["nonce"], str) and _HEX32_RE.fullmatch(obj["nonce"])):
        return False
    captured = obj["captured_at"]
    captured_at = parse_utc(captured) if isinstance(captured, str) else None
    if captured_at is None or not _CAPTURED_RE.fullmatch(captured):
        return False
    if not (isinstance(obj["profile_key"], str) and _HEX32_RE.fullmatch(obj["profile_key"])):
        return False
    account = obj["account_key"]
    if not (account == UNATTRIBUTED or (isinstance(account, str) and _HEX32_RE.fullmatch(account))):
        return False
    if obj["plan"] not in PLANS:
        return False
    if obj["agy_version"] is not None and normalize_version(obj["agy_version"]) is None:
        return False
    if obj["alert_gates"] not in ALERT_GATES or not _valid_rules(obj["alert_gates"],
                                                                 obj["alert_rules"]):
        return False
    if obj["frame_state"] not in FRAME_STATES:
        return False
    buckets = obj["buckets"]
    if not isinstance(buckets, dict) or set(buckets) != set(BUCKET_IDS):
        return False
    if not all(_valid_bucket(buckets[b], captured_at) for b in BUCKET_IDS):
        return False
    all_absent = all(buckets[b]["state"] == STATE_ABSENT for b in BUCKET_IDS)
    if (obj["frame_state"] == "ok") == all_absent:
        return False
    diagnostics = obj["diagnostics"]
    if not (isinstance(diagnostics, dict) and set(diagnostics) == {"unknown_buckets"}):
        return False
    unknown = diagnostics["unknown_buckets"]
    if not (isinstance(unknown, int) and not isinstance(unknown, bool) and unknown >= 0):
        return False
    return obj["receipt_id"] == receipt_id(obj)


def frame_digest(receipt: dict) -> str:
    """The compare-and-publish digest (§6.3): the account, plan, alert gates,
    ``alert_rules``, ``frame_state`` and each bucket's state, reason, used
    percent and normalized reset. The version, diagnostics, capture instant,
    nonce and render inputs are left out."""
    buckets = {}
    for bucket in BUCKET_IDS:
        body = receipt["buckets"][bucket]
        buckets[bucket] = [body.get("state"), body.get("reason"),
                           body.get("used_percent"), body.get("reset_utc")]
    material = {"account_key": receipt["account_key"], "plan": receipt["plan"],
                "alert_gates": receipt["alert_gates"], "alert_rules": receipt["alert_rules"],
                "frame_state": receipt["frame_state"], "buckets": buckets}
    return hashlib.sha256(canonical_bytes(material)).hexdigest()


def slot_of(epoch_seconds: float) -> int:
    """The 15-second UTC slot ``floor(epoch / 15)``."""
    return int(math.floor(epoch_seconds / SLOT_SECONDS))


def slot_of_captured(captured_at: str) -> int:
    when = parse_utc(captured_at)
    if when is None:
        raise ValueError("captured_at: %r" % (captured_at,))
    return slot_of(when.timestamp())


# ── the compact line (§6.1 render, P2) ────────────────────────────────────

def format_countdown(seconds: float) -> str:
    """``XdYh``, ``XhYm`` or ``Ym`` (floored)."""
    total = int(math.floor(seconds))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return "%dd%dh" % (days, hours)
    if hours:
        return "%dh%dm" % (hours, minutes)
    return "%dm" % minutes


def _countdown(reading: BucketReading, captured_at: dt.datetime, fallback) -> "str | None":
    reset = parse_utc(reading.reset_utc) if reading.reset_utc else None
    if reset is not None:
        seconds = (reset - captured_at).total_seconds()
        if seconds >= 0:
            return format_countdown(seconds)
    fallback = _valid_countdown(fallback)
    return format_countdown(fallback) if fallback is not None else None


def render_compact_line(frame: "Frame | None", captured_at: dt.datetime,
                        reset_in_seconds: "Mapping[str, float] | None",
                        terminal_width: "int | None") -> str:
    """P2's compact line (§6.1): one segment per pool that has an applicable
    bucket, ``<Pool> 5h <used>% ↺<countdown> · wk <used>% ↺<countdown>``,
    pools joined by `` │ ``. A ``not_applicable`` 5h part is omitted and an
    unusable, disabled or absent bucket shows ``—``. The line is truncated at
    segment boundaries to ``terminal_width`` (keeping at least one segment).
    With no usable bucket it is the fallback line."""
    if frame is None or frame.frame_state != "ok":
        return FALLBACK_LINE
    if not any(r.state == STATE_USABLE for r in frame.buckets.values()):
        return FALLBACK_LINE
    countdowns = reset_in_seconds or {}
    segments = []
    for pool in POOLS:
        parts, shown = [], False
        for bucket in BUCKET_IDS:
            bucket_pool, minutes = BUCKETS[bucket]
            if bucket_pool != pool:
                continue
            state = applicability(frame, bucket)
            if state == NOT_APPLICABLE:
                continue
            label = COMPACT_WINDOW_LABELS[minutes]
            if state == STATE_USABLE:
                reading = frame.buckets[bucket]
                text = "%s %d%%" % (label, math.floor(reading.used_percent + 1e-9))
                countdown = _countdown(reading, captured_at, countdowns.get(bucket))
                if countdown is not None:
                    text += " ↺" + countdown
                parts.append(text)
                shown = True
            else:
                parts.append(label + " —")
                shown = shown or state != STATE_ABSENT
        if shown:
            segments.append(POOL_LABELS[pool] + " " + " · ".join(parts))
    if not segments:
        return FALLBACK_LINE
    width = terminal_width if (isinstance(terminal_width, int)
                               and not isinstance(terminal_width, bool)
                               and terminal_width > 0) else None
    line = segments[0]
    for segment in segments[1:]:
        candidate = line + " │ " + segment
        if width is not None and len(candidate) > width:
            break
        line = candidate
    return line
