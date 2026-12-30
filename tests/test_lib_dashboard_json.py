"""Pure strict dashboard JSON normalization/encoding contract."""
import json
import math
import pathlib
import subprocess
import sys
import textwrap

import pytest

import _lib_dashboard_json as dashboard_json
from _lib_dashboard_json import encode_dashboard_json, normalize_dashboard_json


def _reject_nonfinite(token: str):
    raise ValueError(f"non-finite JSON token: {token}")


def _peak_in_fresh_interpreter(setup: str, measured: str):
    """``(peak, result)``: tracemalloc's peak over ``measured`` alone, run in
    a fresh interpreter after ``setup``, and the ``result`` it assigns.

    tracemalloc traces every thread of its process. An xdist worker carries
    threads earlier tests left running, and their allocations land in the same
    peak: #1180's nightly run recorded 939,744 bytes for a body whose own peak is
    270,732, and an unrelated allocating thread alone lifts it to 730,000 and
    more. A fresh interpreter runs only the measured thread, so the peak is the
    encoder's own.
    """
    script = "\n".join([
        "import json, math, sys, tracemalloc",
        f"sys.path.insert(0, {str(pathlib.Path(dashboard_json.__file__).parent)!r})",
        "import _lib_dashboard_json as dashboard_json",
        "result = None",
        textwrap.dedent(setup),
        "tracemalloc.start()",
        "try:",
        textwrap.indent(textwrap.dedent(measured), "    "),
        "    _current, peak = tracemalloc.get_traced_memory()",
        "finally:",
        "    tracemalloc.stop()",
        "print(json.dumps([peak, result]))",
    ])
    done = subprocess.run([sys.executable, "-c", script], capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    peak, result = json.loads(done.stdout.splitlines()[-1])
    return peak, result


def test_normalize_dashboard_json_maps_nested_nonfinite_numbers_to_none():
    source = {
        "positive": math.inf,
        "nested": [1.25, -math.inf, (math.nan, True, "kept", None)],
        "integer": 7,
    }

    normalized = normalize_dashboard_json(source)

    assert normalized == {
        "positive": None,
        "nested": [1.25, None, (None, True, "kept", None)],
        "integer": 7,
    }
    assert math.isinf(source["positive"]), "the pure normalizer must not mutate input"


def test_encode_dashboard_json_is_browser_strict_and_preserves_finite_values():
    encoded = encode_dashboard_json(
        {"values": [math.nan, math.inf, -math.inf, 0.0, 2, False, "x", None]},
        ensure_ascii=False,
    )

    assert all(token not in encoded for token in ("NaN", "Infinity", "-Infinity"))
    assert json.loads(encoded, parse_constant=_reject_nonfinite) == {
        "values": [None, None, None, 0.0, 2, False, "x", None],
    }


def test_encode_dashboard_json_does_not_coerce_unsupported_objects():
    with pytest.raises(TypeError):
        encode_dashboard_json({"unsupported": object()})


def test_encode_dashboard_json_fails_on_nonfinite_mapping_keys():
    with pytest.raises(ValueError):
        encode_dashboard_json({math.inf: "not silently rewritten"})


def test_capped_encoder_preserves_exact_wire_and_rejects_before_large_copy():
    value = {
        "ascii": "quote: \" slash: \\",
        "unicode": "שלום 😀",
        "controls": "\b\f\n\r\t\u0001",
        "nested": [math.nan, True, None, 7, 1.25],
    }
    expected = encode_dashboard_json(value).encode("utf-8")

    assert dashboard_json.encode_dashboard_json_bytes_capped(
        value, max_bytes=len(expected),
    ) == expected
    assert dashboard_json.encode_dashboard_json_bytes_capped(
        value, max_bytes=len(expected) - 1,
    ) is None

    # The source string exists before tracing. Rejecting it must not allocate
    # a second escaped/encoded copy merely to discover that it is over cap.
    peak, rejected = _peak_in_fresh_interpreter(
        'oversized = {"body": "x" * (2 * 1024 * 1024)}',
        """
        result = dashboard_json.encode_dashboard_json_bytes_capped(
            oversized, max_bytes=1024) is None
        """)
    assert rejected
    assert peak < 256 * 1024, peak


def _segments_fixture(long_chars: int):
    return {
        "ascii": "quote: \" slash: \\",
        "unicode": "שלום 😀",
        "controls": "\b\f\n\r\t\u0001\u001f",
        "nested": [math.nan, True, None, 7, 1.25, -0.0, 10 ** 30,
                   (math.inf, "t", [], {}), {"k": -math.inf}],
        1: "int key", 2.5: "float key", True: "bool key", None: "null key",
        "long": ("ab\u0001😀\"" * (long_chars // 5 + 1))[:long_chars],
        "empty": {"d": {}, "l": [], "t": ()},
    }


@pytest.mark.parametrize("ensure_ascii", [False, True])
@pytest.mark.parametrize("segment_bytes", [64, 65536])
def test_streamed_segments_concatenate_to_the_one_shot_encoding(
        ensure_ascii, segment_bytes):
    """#862 §5.11: the oversized delivery path emits bounded segments whose
    concatenation is byte-identical to the one-shot strict encoder, key order,
    separators, escapes and non-finite normalization included, splitting a
    string longer than one segment. Detects: an oversized /api/data or SSE
    body differing from the body every other size receives."""
    value = _segments_fixture(3 * segment_bytes)
    expected = dashboard_json.encode_dashboard_json_bytes(
        value, ensure_ascii=ensure_ascii)
    segments = list(dashboard_json.iter_dashboard_json_segments(
        value, ensure_ascii=ensure_ascii, segment_bytes=segment_bytes))
    assert b"".join(segments) == expected
    assert all(0 < len(s) <= segment_bytes for s in segments)
    assert len(segments) > 3, "non-vacuity: the long string was split"


@pytest.mark.parametrize("bad, error", [
    ({"unsupported": object()}, TypeError),
    ({math.inf: "key"}, ValueError),
    ({(1, 2): "key"}, TypeError),
])
def test_streamed_segments_fail_like_the_one_shot_encoder(bad, error):
    with pytest.raises(error):
        dashboard_json.encode_dashboard_json_bytes(bad)
    with pytest.raises(error):
        list(dashboard_json.iter_dashboard_json_segments(bad))


def test_streamed_segments_never_hold_the_whole_body():
    """The streamed encoding of a 4 MiB value never allocates the body, an
    escaped copy of its long string or a normalized copy of the tree."""
    peak, total = _peak_in_fresh_interpreter(
        """
        value = {"rows": [{"t": "x" * 1024, "v": math.nan}
                          for _ in range(2048)],
                 "long": "y" * (2 * 1024 * 1024)}
        """,
        """
        result = 0
        for segment in dashboard_json.iter_dashboard_json_segments(value):
            result += len(segment)
        """)
    assert total > 4 * 1024 * 1024
    assert peak < 512 * 1024, peak


def test_admission_count_is_the_exact_sent_wire():
    """The admission compares the exact ensure_ascii=False body delivery
    sends, long strings included."""
    value = _segments_fixture(100_000)
    size = len(dashboard_json.encode_dashboard_json_bytes(
        value, ensure_ascii=False))
    assert not dashboard_json.dashboard_json_exceeds(value, size)
    assert dashboard_json.dashboard_json_exceeds(value, size - 1)


def _copy_with_overlays(value, leaf, overlays, path=()):
    """The per-delivery copy `FrozenTreeWire` must encode like: mappings
    keyed by `str(key)`, sequences as lists, leaves through `leaf`, then each
    overlay assigned onto its mapping's copy."""
    from collections.abc import Mapping
    if isinstance(value, Mapping):
        out = {str(k): _copy_with_overlays(v, leaf, overlays, path + (str(k),))
               for k, v in value.items()}
        if path in overlays:
            key, item = overlays[path]
            out[key] = item
        return out
    if isinstance(value, (tuple, list)):
        return [_copy_with_overlays(v, leaf, overlays, path + (i,))
                for i, v in enumerate(value)]
    return leaf(value)


@pytest.mark.parametrize("tree, overlays", [
    pytest.param({"rows": ({"key": "a"}, {"key": "b", "title": "old"}, {})},
                 {("rows", 0): ("title", "new😀\"\u0001"),
                  ("rows", 1): ("title", "replaced in place"),
                  ("rows", 2): ("title", "first key")},
                 id="append-replace-empty"),
    pytest.param({1: "int key", "1": "str key", "x": (math.nan, math.inf)},
                 {}, id="colliding-str-keys"),
    pytest.param({"when": "LEAF", "long": "é" * 70_000, "n": [1, 2.5, None]},
                 {("missing",): ("never", "applied")}, id="leaf-long-string"),
])
def test_frozen_tree_walk_encodes_like_its_per_delivery_copy(tree, overlays):
    """#862 §1 F1.1: the in-place walk of a frozen source tree (with the
    request-local overlays recorded on it) streams exactly the bytes of the
    copy every admitted delivery encodes, and its bound is never below them.
    Detects: an oversized delivery whose source trees differ from the
    admitted body (key order, collisions, a replaced or appended title, the
    leaf conversion), or a bound that under-counts them."""
    import types

    def leaf(value):
        return "converted" if value == "LEAF" else value

    frozen = types.MappingProxyType(tree)
    node = dashboard_json.FrozenTreeWire(
        frozen, leaf=leaf, overlays=dict(overlays))
    expected = dashboard_json.encode_dashboard_json_bytes(
        {"data": _copy_with_overlays(frozen, leaf, overlays)},
        ensure_ascii=False)
    streamed = b"".join(dashboard_json.iter_dashboard_json_segments(
        {"data": node}, ensure_ascii=False, segment_bytes=4096))
    assert streamed == expected
    bound = dashboard_json.dashboard_wire_bound({"data": node}, 1 << 30)
    assert bound >= len(expected)
    # The size memo answers the next snapshot sharing the tree identically.
    assert dashboard_json.dashboard_wire_bound({"data": node}, 1 << 30) == bound
