"""#929 S1 A4, #930 A7: every unaffected Claude amount is float-identical.

Adding the Haiku 5.5 whole-request (100K prompt-length) card must not move a
single ULP for any card already in ``CLAUDE_MODEL_PRICING``. The literals below
were captured on the unmodified tree (``origin/main`` 66743ebc0) BEFORE any
caller was adapted to the new API, from the kernel (``_calculate_entry_cost``)
and the cache-report kernel (``_compute_entry_cache_dollars``), and are
compared by ``float.hex()`` — exact equality, never approx.

The cases cover the shapes the #929 change could plausibly perturb: a card
with NO tier on the ``h == 0`` early return and on the mixed-TTL proportional
form (Fable 5), the fast multiplier (Opus 5.5) and a just-under-100K flat
Haiku 4.5 request that a mis-scoped whole-request selector would wrongly
reprice. The two Sonnet 4.5 rows are the exception: #930 corrected that card to
bill the WHOLE request at its premium rates over 200,000 prompt tokens, so
their values are the written-out vendor arithmetic of ``_sonnet_premium``, not
a capture.

``CARD_DIGESTS`` extends that to EVERY card that existed at the merge base
except ``claude-haiku-5-5`` and the four Sonnet 4/4.5 identifiers #930
corrected. For each card the test walks ``_grid()`` (2,880 points: input x output x cache creation
x cache read x 1h split x speed, covering the 100,000/100,001 and
200,000/200,001 boundaries, ``h`` in {None, 0, 1, 123,456} and both speeds) and
hashes the canonical serialization ``_canonical_line``: one UTF-8 line per grid
point, in grid order,

    f"{i}|{o}|{cc}|{cr}|{h}|{speed}|{kernel}|{saved}|{wasted}|{net}\n"

where ``kernel`` is ``_calculate_entry_cost(model, usage, mode="calculate")``
and saved/wasted/net are ``_compute_entry_cache_dollars``, each as
``float.hex()``. One SHA-256 per card, so a failure names the card.

How the digests were generated: NOT from this tree. The two modules
(``bin/_lib_pricing.py`` and ``bin/_lib_cache_report.py``) were copied from the
merge base 66743ebc0, the same grid was evaluated against those copies (the
merge-base ``_compute_entry_cache_dollars`` has no ``input_tokens`` keyword; the
head call passes the request's ``input_tokens``), and the per-card digests were
computed twice — from that run's recorded per-case hex values and by
re-executing the merge-base modules — and agreed.

Regenerating one digest after an INTENTIONAL vendor-rate change to that card:
check out the commit that makes the change, confirm the change is the only
pricing difference, then evaluate ``_card_digest(model)`` from this module on
that tree and paste the new value for that one card with a comment naming
the change. Never regenerate every digest from the head code as a matter of
course: that would pin whatever the head computes, including a regression.

``SONNET_AT_OR_UNDER_200K_DIGEST`` is the same serialization for the four
Sonnet 4/4.5 cards, restricted to the grid points #930 must not move: prompt
(input + creation + read) at or under 200,000 AND output at or under 200,000
(528 points; output over 200,000 used to take the marginal premium). It was
captured the same way, from ``bin/`` as exported from the base commit
12c0c722f, never from the changed code: that run also reproduced each card's
former full digest, and all four restricted digests were equal.

The three Claude 4.6 cards had a premium over 200,000 prompt tokens until
2026-03-13T17:19:01Z (#1231). Every pin above is evaluated for a request AT that
instant, where no card may move; ``test_claude_46_requests_outside_the_premium``
covers the requests before it that the premium never applied to.
"""
from __future__ import annotations

import hashlib
import pathlib
import sys

_BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import _lib_pricing as pricing  # noqa: E402
import _lib_cache_report as cache_report  # noqa: E402
import _lib_cost_provenance as prov  # noqa: E402

HAIKU55 = "claude-haiku-5-5"
BEFORE_END = "2026-03-13T17:19:00.999999Z"
AT_END = "2026-03-13T17:19:01Z"
SONNETS = ("claude-sonnet-4-20250514", "claude-4-sonnet-20250514",
           "claude-sonnet-4-5", "claude-sonnet-4-5-20250929")


def _sonnet_premium(*, i, o, cc, cr, h=0):
    """(kernel, saved, wasted, net) hex of one Sonnet 4.5 request over 200,000
    prompt tokens, from the vendor's $6 / $22.50 / $7.50 / $0.60 per MTok."""
    inp, out, write_5m, read = 6e-06, 2.25e-05, 7.5e-06, 6e-07
    kernel = (i * inp + o * out + ((cc - h) * write_5m + h * (inp * 2.0))
              + cr * read)
    saved = cr * (inp - read)
    wasted = h * (inp * 2.0 - inp) + (cc - h) * (write_5m - inp)
    return tuple(v.hex() for v in (kernel, saved, wasted, saved - wasted))

# (model, usage kwargs, kernel hex, cache-report saved hex, wasted hex, net hex)
EXPECTED = [
    ("claude-sonnet-4-5",
     {"input_tokens": 300000, "output_tokens": 250000,
      "cache_creation_tokens": 555205, "cache_read_tokens": 300000},
     # $11.7690375; saved 1.62, wasted 0.8328075, net 0.7871925 (#930).
     "0x1.789bf487fcb92p+3", "0x1.9eb851eb851ebp+0",
     "0x1.aa65bea0ba1f5p-1", "0x1.930ae536501e1p-1"),
    ("claude-sonnet-4-5",
     {"input_tokens": 1000, "output_tokens": 2000,
      "cache_creation_tokens": 555205, "cache_read_tokens": 10, "h": 123456},
     # $4.7705955; saved 0.000054, wasted 1.3883595, net -1.3883055 (#930).
     "0x1.31516fc9bc771p+2", "0x1.c4fc1df3300dep-15",
     "0x1.636b873797460p+0", "-0x1.6367fd3f5b5fap+0"),
    ("claude-fable-5",
     {"input_tokens": 7, "output_tokens": 11,
      "cache_creation_tokens": 555205, "cache_read_tokens": 13},
     "0x1.bc345ae5ffa3cp+2", "0x1.eabbcb1cc9646p-14",
     "0x1.6354c985f06f6p+0", "-0x1.634d1e96c3fc4p+0"),
    ("claude-fable-5",
     {"input_tokens": 7, "output_tokens": 11,
      "cache_creation_tokens": 555205, "cache_read_tokens": 13, "h": 123456},
     "0x1.f776a0dbad3a6p+2", "0x1.eabbcb1cc9646p-14",
     "0x1.282ef0ae53650p+1", "-0x1.282b1b36bd2b7p+1"),
    ("claude-opus-5-5",
     {"input_tokens": 123457, "output_tokens": 8765,
      "cache_creation_tokens": 45678, "cache_read_tokens": 234567,
      "h": 12345, "speed": "fast"},
     "0x1.f682c3943ee6cp+0", "0x1.c85fa15047403p+0",
     "0x1.52cadddf43c7fp-3", "0x1.9e0645945ec73p+0"),
    ("claude-haiku-4-5",
     {"input_tokens": 99999, "output_tokens": 1,
      "cache_creation_tokens": 2, "cache_read_tokens": 3},
     "0x1.99a0baf60ab3bp-4", "0x1.6a634b28f33e5p-19",
     "0x1.0c6f7a0b5ed90p-21", "0x1.27476ca61b881p-19"),
]


# Per-card SHA-256 over the canonical grid serialization, computed from the
# merge-base (66743ebc0) modules; see the module docstring.
CARD_DIGESTS = {
    "claude-3-5-haiku-20241022":
        "81b8384d0528eed22e51b17cfa63e65ba4365cbefbc271a5cbc34754690b24ff",
    "claude-3-5-haiku-latest":
        "c1f8dd2378f516add17aadfc29f5918a0c4ced7a8d85da6d01ad095f03eaaa21",
    "claude-3-5-sonnet-20240620":
        "ef95798310e0b63b252a5600ad3528228b98f9e2bb4f75195424e4e557ec5ecd",
    "claude-3-5-sonnet-20241022":
        "ef95798310e0b63b252a5600ad3528228b98f9e2bb4f75195424e4e557ec5ecd",
    "claude-3-5-sonnet-latest":
        "ef95798310e0b63b252a5600ad3528228b98f9e2bb4f75195424e4e557ec5ecd",
    "claude-3-7-sonnet-20250219":
        "ef95798310e0b63b252a5600ad3528228b98f9e2bb4f75195424e4e557ec5ecd",
    "claude-3-7-sonnet-latest":
        "ef95798310e0b63b252a5600ad3528228b98f9e2bb4f75195424e4e557ec5ecd",
    "claude-3-haiku-20240307":
        "1c4df7b6eaeba6e89f11a5f67472c310d82c79c89437168843b54d1e30284942",
    "claude-3-opus-20240229":
        "4a0c54c339ebbcb97b69565d914e36f657f74290cfb75cec5ff261fedc97f0a3",
    "claude-3-opus-latest":
        "4a0c54c339ebbcb97b69565d914e36f657f74290cfb75cec5ff261fedc97f0a3",
    "claude-4-opus-20250514":
        "4a0c54c339ebbcb97b69565d914e36f657f74290cfb75cec5ff261fedc97f0a3",
    "claude-fable-5":
        "c2f6aca72cb687577f209286ffb33fd2e0feca717f630c5227e9e77d7e8abc24",
    "claude-fable-5-1":
        "9f749bbf327d78f3d38bab3b53faa8076bf4a232fbaf17b2214c8c388866c44a",
    "claude-haiku-4-5":
        "c1f8dd2378f516add17aadfc29f5918a0c4ced7a8d85da6d01ad095f03eaaa21",
    "claude-haiku-4-5-20251001":
        "c1f8dd2378f516add17aadfc29f5918a0c4ced7a8d85da6d01ad095f03eaaa21",
    "claude-mythos-5":
        "c2f6aca72cb687577f209286ffb33fd2e0feca717f630c5227e9e77d7e8abc24",
    "claude-mythos-5-1":
        "9f749bbf327d78f3d38bab3b53faa8076bf4a232fbaf17b2214c8c388866c44a",
    "claude-mythos-preview":
        "dfdaaad023746db489f440fcc503b1aac60d61d7d8d1c03747ef230b3a7d0128",
    "claude-opus-4-1":
        "4a0c54c339ebbcb97b69565d914e36f657f74290cfb75cec5ff261fedc97f0a3",
    "claude-opus-4-1-20250805":
        "4a0c54c339ebbcb97b69565d914e36f657f74290cfb75cec5ff261fedc97f0a3",
    "claude-opus-4-20250514":
        "4a0c54c339ebbcb97b69565d914e36f657f74290cfb75cec5ff261fedc97f0a3",
    "claude-opus-4-5":
        "2e10ad64331385afc70ba0fade87b1aef540d444c67c75deb09f9c253057befd",
    "claude-opus-4-5-20251101":
        "2e10ad64331385afc70ba0fade87b1aef540d444c67c75deb09f9c253057befd",
    "claude-opus-4-6":
        "4c0ae588505712735322aa7e98dfa5d7b4a652ecacff6defaef1b925494e8f9a",
    "claude-opus-4-6-20260205":
        "4c0ae588505712735322aa7e98dfa5d7b4a652ecacff6defaef1b925494e8f9a",
    "claude-opus-4-7":
        "4c0ae588505712735322aa7e98dfa5d7b4a652ecacff6defaef1b925494e8f9a",
    "claude-opus-4-7-20260416":
        "4c0ae588505712735322aa7e98dfa5d7b4a652ecacff6defaef1b925494e8f9a",
    "claude-opus-4-8":
        "1494d7e92dad79e1b9e701884908319f60ee461be7cf691f55753e414f572930",
    "claude-opus-5":
        "1494d7e92dad79e1b9e701884908319f60ee461be7cf691f55753e414f572930",
    "claude-opus-5-5":
        "eace45a71fec4f6eabe18924f00990f784170c24ab29ffb5524d0ea577ed6176",
    "claude-sonnet-4-6":
        "ef95798310e0b63b252a5600ad3528228b98f9e2bb4f75195424e4e557ec5ecd",
    "claude-sonnet-5":
        "184b8281376b30d1c612040274997cd45350d92cd80b4f0d42618d5c4c4b2c88",
    "claude-sonnet-5-5":
        # #936: intentional $0.10/MTok cache-read cut, recaptured on c9c0896e2.
        # Restoring only the old read rate reproduces the merge-base digest;
        # every other card and the complete grid remain unchanged.
        "9f787b76753dbf9ef74acc3fe6c8358737a270500206c62b54e9a27137910f6a",
}

# Captured from the base commit 12c0c722f; see the module docstring.
SONNET_AT_OR_UNDER_200K_DIGEST = (
    "bc79d0f86b34fdbd7d9cb67648f10e6b10c39ecbda026f12c3deee1d79599d45")

_INPUTS = (0, 7, 300_000)
_OUTPUTS = (0, 11, 250_000)
_CREATES = (0, 1, 7, 99_999, 100_000, 100_001, 199_999, 200_000, 200_001,
            555_205)
_READS = (0, 13, 100_001, 300_000)
_ONE_HOURS = (None, 0, 1, 123_456)
_SPEEDS = (None, "fast")


def _grid():
    for i in _INPUTS:
        for o in _OUTPUTS:
            for cc in _CREATES:
                for cr in _READS:
                    for h in _ONE_HOURS:
                        for speed in _SPEEDS:
                            yield i, o, cc, cr, h, speed


def _canonical_line(model, i, o, cc, cr, h, speed, request_at=AT_END):
    usage = pricing.claude_usage_dict(
        cache_1h_tokens=h, speed=speed, input_tokens=i, output_tokens=o,
        cache_creation_tokens=cc, cache_read_tokens=cr)
    kernel = pricing._calculate_entry_cost(
        model, usage, mode="calculate", request_at=request_at)
    saved, wasted, net = cache_report._compute_entry_cache_dollars(
        model, cc, cr, input_tokens=i, pricing=pricing.CLAUDE_MODEL_PRICING,
        cache_1h_tokens=usage.get("cache_creation_1h_input_tokens"),
        speed=speed, request_at=request_at)
    return (f"{i}|{o}|{cc}|{cr}|{h}|{speed}|{kernel.hex()}|{saved.hex()}|"
            f"{wasted.hex()}|{net.hex()}\n")


def _card_digest(model, points=None):
    digest = hashlib.sha256()
    for point in _grid() if points is None else points:
        digest.update(_canonical_line(model, *point).encode("utf-8"))
    return digest.hexdigest()


def _at_or_under_200k():
    for point in _grid():
        i, o, cc, cr, _h, _speed = point
        if i + cc + cr <= 200_000 and o <= 200_000:
            yield point


def _usage(kw):
    kw = dict(kw)
    return pricing.claude_usage_dict(
        cache_1h_tokens=kw.pop("h", None), speed=kw.pop("speed", None), **kw)


def test_kernel_cost_is_byte_stable():
    for model, kw, kernel_hex, _s, _w, _n in EXPECTED:
        got = pricing._calculate_entry_cost(
            model, _usage(kw), mode="calculate", request_at=AT_END)
        assert got.hex() == kernel_hex, (model, kw, got.hex(), kernel_hex)


def _creation_only(model, creation, one_hour):
    return pricing._calculate_entry_cost(model, pricing.claude_usage_dict(
        cache_1h_tokens=one_hour, speed=None,
        cache_creation_tokens=creation), mode="calculate",
        request_at=AT_END).hex()


def test_creation_forms_keep_their_base_card_bits():
    """Detects one cache-creation form replacing the other at a base card, which
    moves retained costs by an ULP: a Sonnet request at exactly 200,000 keeps
    the proportional form, Haiku 5.5 at exactly 100,000 the direct one."""
    assert _creation_only(
        "claude-sonnet-4-5", 200_000, 50_001) == "0x1.b999e518f3eccp-1"
    assert _creation_only(HAIKU55, 100_000, 50_001) == "0x1.0a3dc12baeda7p-6"


def test_sonnet_premium_creation_uses_the_direct_form():
    """Detects a selected Sonnet premium card priced through the proportional
    form (0x1.f333b1077468ap+0) or the retired marginal split."""
    assert _creation_only(
        "claude-sonnet-4-5", 200_001, 100_000) == "0x1.f333b10774688p+0"


def test_sonnet_rows_are_the_vendor_premium_arithmetic():
    """Detects an EXPECTED Sonnet row pinned from the code under test instead
    of from the vendor's rates."""
    for model, kw, *pinned in EXPECTED:
        if model == "claude-sonnet-4-5":
            assert tuple(pinned) == _sonnet_premium(
                i=kw["input_tokens"], o=kw["output_tokens"],
                cc=kw["cache_creation_tokens"], cr=kw["cache_read_tokens"],
                h=kw.get("h", 0))


def test_cache_report_is_byte_stable():
    for model, kw, _k, saved_hex, wasted_hex, net_hex in EXPECTED:
        usage = _usage(kw)
        got = cache_report._compute_entry_cache_dollars(
            model, usage["cache_creation_input_tokens"],
            usage["cache_read_input_tokens"],
            input_tokens=kw["input_tokens"],
            pricing=pricing.CLAUDE_MODEL_PRICING,
            cache_1h_tokens=usage.get("cache_creation_1h_input_tokens"),
            speed=usage.get("speed"), request_at=AT_END)
        assert tuple(v.hex() for v in got) == (saved_hex, wasted_hex, net_hex), (
            model, kw)


def test_other_cards_have_no_provenance_violations():
    violations = prov.claude_card_rate_violations(
        pricing.current_pricing_snapshot())
    others = set(pricing.CLAUDE_MODEL_PRICING) - {HAIKU55}
    assert others, "precondition: the live table has other cards"
    offending = [v for v in violations if v[0] in others]
    assert offending == []


def test_every_merge_base_card_is_still_priced():
    pinned = set(CARD_DIGESTS) | set(SONNETS)
    assert len(CARD_DIGESTS) + len(SONNETS) == len(pinned) == 37
    assert HAIKU55 not in pinned
    missing = sorted(pinned - set(pricing.CLAUDE_MODEL_PRICING))
    assert missing == []
    # Cards added after the merge base (Haiku 5.5 and any later model) are
    # outside this pin: a future pricing sync must not have to edit it.
    assert HAIKU55 in pricing.CLAUDE_MODEL_PRICING


def test_every_merge_base_card_digest_is_byte_stable():
    moved = {model: _card_digest(model) for model in CARD_DIGESTS}
    moved = {model: got for model, got in moved.items()
             if got != CARD_DIGESTS[model]}
    assert moved == {}, sorted(moved)


def test_sonnet_requests_at_or_under_200k_are_byte_stable():
    """Detects #930 moving a Sonnet 4/4.5 amount outside its exemption: a
    request whose prompt and output are both at or under 200,000."""
    got = {model: _card_digest(model, _at_or_under_200k())
           for model in SONNETS}
    assert got == dict.fromkeys(SONNETS, SONNET_AT_OR_UNDER_200K_DIGEST)


def test_claude_46_requests_outside_the_premium_are_byte_stable():
    """Detects the dated premium moving a Claude 4.6 amount it never applied
    to: a fast request, or one at or under 200,000 prompt tokens, before the
    premium ended equals the same request after it (#1231 A7)."""
    points = [p for p in _grid()
              if p[5] == "fast" or p[0] + p[2] + p[3] <= 200_000]
    assert {p[5] for p in points} == {None, "fast"}
    for model in ("claude-opus-4-6", "claude-opus-4-6-20260205",
                  "claude-sonnet-4-6"):
        moved = [p for p in points
                 if _canonical_line(model, *p, request_at=BEFORE_END)
                 != _canonical_line(model, *p)]
        assert moved == [], model
