"""Property-based checks of the JCS module (the RFC vectors live in conformance/)."""

import json
import math

from hypothesis import given
from hypothesis import strategies as st

from buldoz_core import canonicalize, digest

# I-JSON values: no lone surrogates, finite doubles, safe integers.
text = st.text(st.characters(exclude_categories=("Cs",)))
scalars = (
    st.none()
    | st.booleans()
    | st.integers(-(2**70), 2**70)
    | st.floats(allow_nan=False, allow_infinity=False)
    | text
)
values = st.recursive(
    scalars,
    lambda children: st.lists(children, max_size=4) | st.dictionaries(text, children, max_size=4),
    max_leaves=25,
)


@given(values)
def test_output_is_json_that_reparses_to_the_same_canonical_form(value):
    out = canonicalize(value)
    assert canonicalize(json.loads(out)) == out


@given(st.dictionaries(text, scalars, max_size=6))
def test_key_insertion_order_does_not_matter(value):
    reordered = dict(reversed(list(value.items())))
    assert canonicalize(reordered) == canonicalize(value)
    assert digest(reordered) == digest(value)


@given(st.floats(allow_nan=False, allow_infinity=False))
def test_numbers_round_trip_exactly(x):
    parsed = float(json.loads(canonicalize(x)))  # JSON numbers are doubles
    assert parsed == x
    assert math.copysign(1, parsed) > 0 or x != 0  # -0 is serialized as 0


def test_number_spelling_does_not_change_the_hash():
    assert digest(json.loads('{"a": 4.50, "b": 2e-3}')) == digest({"b": 0.002, "a": 4.5})


def test_escapes():
    assert canonicalize("\u000f\n\"\\/€") == '"\\u000f\\n\\"\\\\/€"'.encode()


def test_integral_float_and_int_agree():
    assert canonicalize(4.0) == canonicalize(4) == b"4"
