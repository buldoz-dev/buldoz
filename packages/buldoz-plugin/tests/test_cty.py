"""cty msgpack / JSON DynamicValue codec (step 4c).

Byte vectors are derived by hand from go-cty @5203df261916 (cited per case);
the shape cases mirror cty/msgpack/roundtrip_test.go."""

from __future__ import annotations

import math
from decimal import Decimal

import msgpack
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from buldoz_plugin import cty
from buldoz_plugin.cty import (
    BOOL,
    DYNAMIC,
    NUMBER,
    STRING,
    UNKNOWN,
    CtyError,
    ListType,
    MapType,
    SetType,
    TupleType,
    Typed,
    Unknown,
    object_type,
)
from buldoz_plugin.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2 as tf6

H = bytes.fromhex

# --------------------------------------------------------------------------- types


@pytest.mark.parametrize("text, expected", [
    (b'"string"', STRING),
    (b'"number"', NUMBER),
    (b'"bool"', BOOL),
    (b'"dynamic"', DYNAMIC),
    (b'["list","string"]', ListType(STRING)),
    (b'["set",["map","number"]]', SetType(MapType(NUMBER))),
    (b'["tuple",["string","bool"]]', TupleType((STRING, BOOL))),
    (b'["object",{"b":"number","a":"string"}]', object_type({"a": STRING, "b": NUMBER})),
    (b'["object",{"a":"string","b":"bool"},["b"]]', object_type({"a": STRING, "b": BOOL}, ["b"])),
])
def test_parse_type(text, expected):
    assert cty.parse_type(text) == expected


@pytest.mark.parametrize("bad", [b'"str"', b'["list"]', b'["object",{"a":"string"},["z"]]', b'["tuple","x"]',
                                 b"{", b'["capsule","x"]'])
def test_parse_type_refuses(bad):
    with pytest.raises(CtyError):
        cty.parse_type(bad)


def test_type_json_matches_go_marshal():
    """cty/json.go:16-92: compact, sorted attribute names (encoding/json sorts
    map keys), optional names sorted as a third element, HTML-escaped like Go."""
    t = object_type({"z": ListType(NUMBER), "a": TupleType((STRING, DYNAMIC))}, ["z"])
    assert cty.type_json(t) == b'["object",{"a":["tuple",["string","dynamic"]],"z":["list","number"]},["z"]]'
    assert cty.type_json(object_type({"<&>": BOOL})) == b'["object",{"\\u003c\\u0026\\u003e":"bool"}]'
    assert cty.parse_type(cty.type_json(t)) == t


def test_implied_type_follows_terraform_literals():
    assert cty.implied_type(["a", 1]) == TupleType((STRING, NUMBER))
    assert cty.implied_type({"Key": "k", "Value": "v"}) == object_type({"Key": STRING, "Value": STRING})
    assert cty.implied_type([]) == TupleType(())
    assert cty.implied_type(True) == BOOL
    assert cty.implied_type(None) == DYNAMIC
    assert cty.implied_type(Typed(ListType(STRING), ["a"])) == ListType(STRING)


# --------------------------------------------------------------------------- msgpack vectors


@pytest.mark.parametrize("value, t, wire", [
    # marshal.go:62-67 null → nil
    (None, STRING, "c0"),
    # unknown.go:18-26: fixext1, type 0, one zero byte
    (UNKNOWN, STRING, "d400 00"),
    (UNKNOWN, DYNAMIC, "d400 00"),
    # marshal.go:75-80 strings
    ("hello", STRING, "a5 68656c6c6f"),
    ("", STRING, "a0"),
    # marshal.go:89-91 exact int64 → compact int (vmihailenco v5 encode_number.go:126-138)
    (1, NUMBER, "01"),
    (-1, NUMBER, "ff"),
    (9223372036854775807, NUMBER, "cf 7fffffffffffffff"),
    # marshal.go:92-93 exact non-integral float64, never compacted (marshal.go:36-38)
    (1.5, NUMBER, "cb 3ff8000000000000"),
    (3.0, NUMBER, "03"),  # integral: Int64 is exact first
    # marshal.go:94-95 otherwise decimal text: beyond int64 …
    (9223372036854775808, NUMBER, "b3 39323233333732303336383534373735383038"),
    # … including integral floats out of int64 range, written at their shortest digits
    (1e20, NUMBER, "b5 313030303030303030303030303030303030303030"),
    # … and precision float64 cannot hold
    (Decimal("0.1000000000000000000001"), NUMBER, "b8 302e31303030303030303030303030303030303030303031"),
    # infinity.go + marshal.go:84-87
    (math.inf, NUMBER, "cb 7ff0000000000000"),
    (True, BOOL, "c3"),
    # marshal.go:111-126 lists and sets are arrays
    (["a", None], ListType(STRING), "92 a161 c0"),
    (["a"], SetType(STRING), "91 a161"),
    # marshal.go:127-147 maps (cty iterates keys sorted)
    ({"b": 2, "a": 1}, MapType(NUMBER), "82 a161 01 a162 02"),
    # marshal.go:148-166 tuples
    (["a", 1], TupleType((STRING, NUMBER)), "92 a161 01"),
    # marshal.go:167-195 objects: every attribute, names sorted, missing ones null
    ({"b": 1, "a": "x"}, object_type({"a": STRING, "b": NUMBER, "c": BOOL}), "83 a161 a178 a162 01 a163 c0"),
    # marshal.go:55-57 + dynamic.go:16-30: [type JSON as bin, value]
    ("hi", DYNAMIC, "92 c408 22737472696e6722 a2 6869"),
    (["a"], DYNAMIC, "92 c414 5b227475706c65222c5b22737472696e67225d5d 91 a161"),
    (None, DYNAMIC, "c0"),
    (Typed(ListType(STRING), ["a"]), DYNAMIC, "92 c411 5b226c697374222c22737472696e67225d 91 a161"),
])
def test_msgpack_vectors(value, t, wire):
    expected = H(wire.replace(" ", ""))
    assert cty.encode_msgpack(value, t) == expected
    decoded = cty.decode_msgpack(expected, t)
    plain = value.value if isinstance(value, Typed) else value
    if isinstance(plain, dict) and isinstance(t, cty.ObjectType):
        plain = {k: plain.get(k) for k in t.attrs}
    assert decoded == plain


@pytest.mark.parametrize("unknown, t, wire", [
    # unknown.go:57-61 + 128-139: ext 12 (ext8 header for 3 bytes) holding {1: false}
    (Unknown({"not_null": True}), STRING, "c7 03 0c 81 01 c2"),
    # unknown.go:87-102: string prefix after nullness
    (Unknown({"not_null": True, "prefix": "ab"}), STRING, "c7 07 0c 82 01 c2 02 a2 6162"),
    # unknown.go:63-86: number bounds as [number, inclusive] tuples
    (Unknown({"number_min": (0, True)}), NUMBER, "c7 05 0c 81 03 92 00 c3"),
    (Unknown({"number_min": (0, True), "number_max": (1, False)}), NUMBER, "c7 09 0c 82 03 92 00 c3 04 92 01 c2"),
    # unknown.go:103-115: collection lengths (fixext4 for a 4-byte payload)
    (Unknown({"length_min": 1, "length_max": 2}), ListType(STRING), "c7 05 0c 82 05 01 06 02"),
    (Unknown({"length_min": 1}), ListType(STRING), "c7 03 0c 81 05 01"),
    (Unknown({"length_min": 200}), SetType(STRING), "d6 0c 81 05 ccc8"),
    # unknown.go:44-51: a dynamic-typed unknown never carries refinements
    (Unknown({"not_null": True}), DYNAMIC, "d4 00 00"),
    # no applicable refinement → the compact form (unknown.go:118-125)
    (Unknown({"prefix": "x"}), NUMBER, "d4 00 00"),
])
def test_refined_unknown_vectors(unknown, t, wire):
    expected = H(wire.replace(" ", ""))
    assert cty.encode_msgpack(unknown, t) == expected
    decoded = cty.decode_msgpack(expected, t)
    assert isinstance(decoded, Unknown)
    if expected[:1] != b"\xd4":
        assert decoded == unknown


def test_prefix_refinement_is_truncated():
    """unknown.go:94-98: at most 255 bytes, cut back to a whole character."""
    wire = cty.encode_msgpack(Unknown({"prefix": "d" * 255 + "🤷🤷"}), STRING)
    assert cty.decode_msgpack(wire, STRING).refinements["prefix"] == "d" * 255


@pytest.mark.parametrize("wire, t", [
    ("c7 00 00", STRING),  # zero-length extension (unknown.go:158-172)
    ("d4 05 00", NUMBER),  # any type code when length ≤ 1
    ("c7 04 0c 81 63 a1 78", STRING),  # refinement map with an unrecognised key: ignored
    ("92 c408 22737472696e6722 d4 00 00", DYNAMIC),  # [type, unknown]
])
def test_decode_tolerates_unknown_forms(wire, t):
    assert isinstance(cty.decode_msgpack(H(wire.replace(" ", "")), t), Unknown)


@pytest.mark.parametrize("wire, t", [
    ("c7 03 05 81 01 c2", STRING),  # payload with a type code other than 12 (unknown.go:174-179)
    ("a1 61", NUMBER),  # not a number
    ("c3", STRING),
    ("01", BOOL),
    ("91 a161", DYNAMIC),  # a dynamic value needs [type, value]
    ("81 a17a 01", object_type({"a": NUMBER})),  # unsupported attribute
    ("92 01 02", TupleType((NUMBER,))),  # wrong tuple length
    ("c1", STRING),  # never-used msgpack byte
])
def test_decode_refuses(wire, t):
    with pytest.raises(CtyError):
        cty.decode_msgpack(H(wire.replace(" ", "")), t)


def test_decode_accepts_str_type_and_number_text():
    """Other encoders may write the dynamic type as str, numbers as text (unmarshal.go:109-118)."""
    wire = msgpack.packb(['"number"', "123456789012345678901234567890"], use_bin_type=True)
    assert cty.decode_msgpack(wire, DYNAMIC) == 123456789012345678901234567890
    # roundtrip_test.go:17 "awkward fraction": not exact in binary, so it stays a Decimal
    # and goes back out as the same text (marshal.go:94-95), never as a float64.
    assert cty.decode_msgpack(msgpack.packb("0.8"), NUMBER) == Decimal("0.8")
    assert cty.encode_msgpack(Decimal("0.8"), NUMBER) == msgpack.packb("0.8")
    assert cty.decode_msgpack(b"", STRING) is None


@pytest.mark.parametrize("value, t", [
    (1, STRING), ("1", NUMBER), (1, BOOL), (True, NUMBER), (math.nan, NUMBER),
    ("ab", ListType(STRING)), ([1], TupleType(())), ({"z": 1}, object_type({"a": NUMBER})), ([1], MapType(NUMBER)),
])
def test_encode_refuses_nonconforming(value, t):
    with pytest.raises(CtyError):
        cty.encode_msgpack(value, t)


def test_error_paths_name_the_attribute():
    t = object_type({"tags": ListType(object_type({"key": STRING}))})
    with pytest.raises(CtyError, match=r"tags\[0\]\.key"):
        cty.encode_msgpack({"tags": [{"key": 1}]}, t)


# --------------------------------------------------------------------------- JSON


@pytest.mark.parametrize("value, t, text", [
    ({"b": 1, "a": "x"}, object_type({"a": STRING, "b": NUMBER, "c": BOOL}), '{"a":"x","b":1,"c":null}'),
    # cty/json/marshal.go:180-195: dynamic slots carry {"value", "type"}
    ("hi", DYNAMIC, '{"value":"hi","type":"string"}'),
    ([{"k": "v"}], DYNAMIC, '{"value":[{"k":"v"}],"type":["tuple",[["object",{"k":"string"}]]]}'),
    # marshal.go:47: big.Float.Text('f', -1), never an exponent
    (1e20, NUMBER, "100000000000000000000"),
    (0.1, NUMBER, "0.1"),
    (Decimal("1E-7"), NUMBER, "0.0000001"),
    ({"b": 2, "a": 1}, MapType(NUMBER), '{"a":1,"b":2}'),
])
def test_json_vectors(value, t, text):
    assert cty.encode_json(value, t) == text.encode()
    expected = {k: value.get(k) for k in t.attrs} if isinstance(t, cty.ObjectType) else value
    assert _normal(cty.decode_json(text.encode(), t)) == _normal(expected)


def test_json_refuses_unknowns_and_bare_dynamic():
    with pytest.raises(CtyError, match="not known"):  # cty/json/marshal.go:15-17
        cty.encode_json({"a": UNKNOWN}, object_type({"a": STRING}))
    with pytest.raises(CtyError, match="dynamic value"):
        cty.decode_json(b'"bare"', DYNAMIC)
    with pytest.raises(CtyError, match="missing type"):
        cty.decode_json(b'{"value": 1}', DYNAMIC)
    with pytest.raises(CtyError):
        cty.encode_json(math.inf, NUMBER)


def test_json_missing_attributes_are_null():
    """cty/json/unmarshal.go:340-345."""
    assert cty.decode_json(b'{"a": "x"}', object_type({"a": STRING, "b": NUMBER})) == {"a": "x", "b": None}


# --------------------------------------------------------------------------- schemas


def test_block_type_from_tfplugin6_schema():
    S = tf6.Schema
    block = S.Block(
        attributes=[
            S.Attribute(name="name", type=b'"string"', required=True),
            S.Attribute(name="labels", type=b'"dynamic"', optional=True),
            S.Attribute(name="rules", optional=True, nested_type=S.Object(
                nesting=S.Object.LIST, attributes=[S.Attribute(name="port", type=b'"number"', optional=True)])),
        ],
        block_types=[
            S.NestedBlock(type_name="single", nesting=S.NestedBlock.SINGLE,
                          block=S.Block(attributes=[S.Attribute(name="x", type=b'"bool"', optional=True)])),
            S.NestedBlock(type_name="group", nesting=S.NestedBlock.GROUP,
                          block=S.Block(attributes=[S.Attribute(name="x", type=b'"bool"', optional=True)])),
            S.NestedBlock(type_name="items", nesting=S.NestedBlock.LIST,
                          block=S.Block(attributes=[S.Attribute(name="v", type=b'"string"', optional=True)])),
            S.NestedBlock(type_name="dyn_items", nesting=S.NestedBlock.LIST,
                          block=S.Block(attributes=[S.Attribute(name="v", type=b'"dynamic"', optional=True)])),
            S.NestedBlock(type_name="tags", nesting=S.NestedBlock.SET,
                          block=S.Block(attributes=[S.Attribute(name="k", type=b'"string"', optional=True)])),
            S.NestedBlock(type_name="by_name", nesting=S.NestedBlock.MAP,
                          block=S.Block(attributes=[S.Attribute(name="n", type=b'"number"', optional=True)])),
        ],
    )
    assert cty.block_type(block) == object_type({
        "name": STRING,
        "labels": DYNAMIC,
        "rules": ListType(object_type({"port": NUMBER})),
        "single": object_type({"x": BOOL}),
        "group": object_type({"x": BOOL}),
        "items": ListType(object_type({"v": STRING})),
        "dyn_items": DYNAMIC,  # decoder_spec.go:124-142
        "tags": SetType(object_type({"k": STRING})),
        "by_name": MapType(object_type({"n": NUMBER})),
    })


def test_block_type_from_tfplugin5_schema():
    block = tf5.Schema.Block(attributes=[tf5.Schema.Attribute(name="byte_length", type=b'"number"', required=True)])
    assert cty.block_type(block) == object_type({"byte_length": NUMBER})


def test_decode_protobuf_dynamic_value_either_field():
    t = object_type({"a": STRING})
    assert cty.decode(tf6.DynamicValue(msgpack=cty.encode_msgpack({"a": "x"}, t)), t) == {"a": "x"}
    assert cty.decode(tf6.DynamicValue(json=b'{"a":"x"}'), t) == {"a": "x"}
    assert cty.decode(tf6.DynamicValue(), t) is None


# --------------------------------------------------------------------------- round-trips (property)

_primitive_types = st.sampled_from([STRING, NUMBER, BOOL])
_types = st.recursive(
    _primitive_types | st.just(DYNAMIC),
    lambda inner: st.one_of(
        inner.map(ListType),
        _primitive_types.map(SetType),
        inner.map(MapType),
        st.lists(inner, max_size=3).map(lambda es: TupleType(tuple(es))),
        st.dictionaries(st.text(min_size=1, max_size=4), inner, max_size=3).map(object_type),
    ),
    max_leaves=6,
)
_numbers = st.one_of(
    st.integers(min_value=-(2**70), max_value=2**70),
    st.floats(allow_nan=False, allow_infinity=False),
)
_dyn_values = st.recursive(
    st.none() | st.booleans() | st.text(max_size=5) | st.integers(-1000, 1000),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(min_size=1, max_size=3), inner, max_size=3),
    max_leaves=6,
)


def _values(t, allow_unknown):
    leaf_unknown = st.just(UNKNOWN) if allow_unknown else st.nothing()
    if t == STRING:
        base = st.text(max_size=8)
    elif t == NUMBER:
        base = _numbers
    elif t == BOOL:
        base = st.booleans()
    elif t == DYNAMIC:
        return st.none() | _dyn_values | leaf_unknown
    elif isinstance(t, ListType | SetType):
        base = st.lists(_values(t.element, allow_unknown), max_size=3)
    elif isinstance(t, MapType):
        base = st.dictionaries(st.text(max_size=4), _values(t.element, allow_unknown), max_size=3)
    elif isinstance(t, TupleType):
        base = st.tuples(*(_values(e, allow_unknown) for e in t.elements)).map(list)
    else:
        base = st.fixed_dictionaries({k: _values(v, allow_unknown) for k, v in t.attributes})
    return st.none() | leaf_unknown | base


def _normal(value, shortest=False):
    """Numbers compared as decoding yields them: integral floats come back as
    ints (exact binary value within int64, shortest digits beyond or in JSON),
    inexact decimals as Decimal."""
    if isinstance(value, float) and math.isfinite(value):
        if value.is_integer() and not shortest and -(2**63) <= value < 2**63:
            return int(value)
        exact = Decimal(repr(value))
        return int(exact) if exact == exact.to_integral_value() else exact
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else value
    if isinstance(value, list):
        return [_normal(v, shortest) for v in value]
    if isinstance(value, dict):
        return {k: _normal(v, shortest) for k, v in value.items()}
    return value


@settings(max_examples=300, deadline=None)
@given(st.data())
def test_msgpack_round_trip(data):
    t = data.draw(_types)
    value = data.draw(_values(t, allow_unknown=True))
    wire = cty.encode_msgpack(value, t)
    assert _normal(cty.decode_msgpack(wire, t)) == _normal(value)
    assert cty.encode_msgpack(cty.decode_msgpack(wire, t), t) == wire


@settings(max_examples=300, deadline=None)
@given(st.data())
def test_json_round_trip(data):
    t = data.draw(_types)
    value = data.draw(_values(t, allow_unknown=False))
    text = cty.encode_json(value, t)
    assert _normal(cty.decode_json(text, t), True) == _normal(value, True)
