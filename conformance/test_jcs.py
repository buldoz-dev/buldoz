"""RFC 8785 conformance, from the RFC's own vectors (fixtures/jcs/rfc8785.json)."""

import json
import struct

import pytest

import adapter
from conftest import FIXTURES, load_json

VECTORS = load_json(FIXTURES / "jcs" / "rfc8785.json")


def _double(hex_bits: str) -> float:
    return struct.unpack(">d", bytes.fromhex(hex_bits))[0]


@pytest.mark.parametrize(
    "row", VECTORS["numbers"], ids=[r["ieee754"] for r in VECTORS["numbers"]]
)
def test_number_serialization(row):
    value = _double(row["ieee754"])
    if row["expected"] is None:  # NaN / Infinity: MUST fail
        with pytest.raises(adapter.Rejected):
            adapter.canonicalize(value)
    else:
        assert adapter.canonicalize(value).decode() == row["expected"]


def test_rfc_sample_bytes():
    # json.loads parses 333333333.33333329 to the same double the RFC uses.
    value = json.loads(VECTORS["sample"]["input_json_text"])
    assert adapter.canonicalize(value).hex() == VECTORS["sample"]["expected_utf8_hex"]


def test_rfc_property_sorting():
    value = json.loads(VECTORS["sorting"]["input_json_text"])
    out = json.loads(adapter.canonicalize(value))
    assert list(out.values()) == VECTORS["sorting"]["expected_value_order"]


@pytest.mark.parametrize(
    "bad",
    ["\ud800", {"\udc00": 1}, float("nan"), float("-inf"), 10**400, b"bytes", {1: "x"}],
    ids=["lone-surrogate", "lone-surrogate-key", "nan", "-inf", "int-overflow", "bytes", "int-key"],
)
def test_non_ijson_rejected(bad):
    with pytest.raises(adapter.Rejected):
        adapter.canonicalize(bad)


def test_integers_are_formatted_as_doubles():
    assert adapter.canonicalize([2**53 - 1, -(2**53 - 1)]) == b"[9007199254740991,-9007199254740991]"
    assert adapter.canonicalize(2**68) == b"295147905179352830000"  # RFC 8785 Appendix B, ~2**68
