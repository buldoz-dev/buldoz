"""Unit checks of the front-end values (no synth needed): tokens, Output,
durations, addresses, import cost."""

from __future__ import annotations

import subprocess
import sys

import pytest

from buldoz import _program
from buldoz._program import BuldozError, UnknownAtSynth
from buldoz.options import go_duration_to_iso
from buldoz.output import TOKEN_RE, Output, cel, secret_ref, to_ir
from buldoz.resource import address_segment

REF = {"$t": "ref", "address": "a", "path": ["Arn"]}


@pytest.fixture(autouse=True)
def fresh_program():
    _program.reset()
    yield
    _program.reset()


def unknown() -> Output:
    return Output(dict(REF), known=False)


def test_token_round_trip_and_check():
    text = f"x-{unknown()}-y"
    assert TOKEN_RE.search(text)
    assert to_ir(text) == {"$t": "interp", "parts": ["x-", REF, "-y"]}
    assert to_ir(str(unknown())) == REF


@pytest.mark.parametrize("mangle", [str.upper, lambda s: s[:6], lambda s: s.encode("ascii", "ignore").decode()])
def test_mangled_tokens_detected(mangle):
    with pytest.raises(BuldozError, match="mangled token"):
        to_ir(mangle(f"x{unknown()}"))


def test_forged_token_detected():
    with pytest.raises(BuldozError, match="mangled token"):
        to_ir("bdz:0:00000000")


def test_unknown_outputs_refuse_inspection():
    out = unknown()
    for action in (bool, int, len, list, lambda o: o == "x"):
        with pytest.raises(UnknownAtSynth):
            action(out)


def test_known_outputs_behave_like_values():
    out = Output.from_input("abc")
    assert out == "abc" and len(out) == 3 and str(out) == "abc" and f"{out}" == "abc"
    assert to_ir(out + "d") == "abcd"


def test_lifting_and_concat():
    assert to_ir(unknown()["k"][0]) == {"$t": "ref", "address": "a", "path": ["Arn", "k", 0]}
    assert to_ir(Output.concat("a", unknown(), 1, True)) == {"$t": "interp", "parts": ["a", REF, "1true"]}
    assert to_ir("p" + unknown()) == {"$t": "interp", "parts": ["p", REF]}


def test_values_to_ir():
    assert to_ir({"$t": "x", "a": 1}) == {"$t": "lit", "v": {"$t": "x", "a": 1}}
    assert to_ir(cel("a + 1", a=unknown())) == {"$t": "cel", "src": "a + 1", "env": {"a": REF}}
    assert to_ir(secret_ref("env:X")) == {"$t": "secret", "ref": "env:X"}
    assert to_ir(Output.unsecret(unknown())) == {"$t": "nonsensitive", "v": REF}
    with pytest.raises(BuldozError, match="unordered"):
        to_ir({"a", "b"})
    with pytest.raises(BuldozError, match="map key"):
        to_ir({str(unknown()): 1})


@pytest.mark.parametrize(("go", "iso"), [
    ("30m", "PT30M"), ("1h", "PT1H"), ("1h30m", "PT1H30M"), ("90s", "PT1M30S"), ("2h0m5s", "PT2H5S"),
    ("PT5M", "PT5M"), ("1.5h", "PT1H30M"),
])
def test_go_durations(go, iso):
    assert go_duration_to_iso(go) == iso


@pytest.mark.parametrize("bad", ["", "5", "1x", "m30", "0s"])
def test_bad_durations(bad):
    with pytest.raises(BuldozError):
        go_duration_to_iso(bad)


def test_address_segments():
    origin = {"file": "m.py", "line": 1}
    assert address_segment("ordersQueue", None, origin) == "ordersQueue"
    assert address_segment("web-1.v2", "eu-west-3a", origin) == "web-1.v2:eu-west-3a"
    for name in ("bad name", "_x", "a/b", ""):
        with pytest.raises(BuldozError):
            address_segment(name, None, origin)
    with pytest.raises(BuldozError):
        address_segment("a", "b c", origin)


def test_import_cost_budget():
    """`import buldoz` + the API modules a program uses: < 60 ms (12 § A1 budget), no jsonschema."""
    code = (
        "import time, sys; t = time.perf_counter(); import buldoz, buldoz.output, buldoz.resource, "
        "buldoz.options, buldoz.config, buldoz.api, buldoz.providers, buldoz.synth.runtime; "
        "print((time.perf_counter() - t) * 1000, 'jsonschema' in sys.modules)"
    )
    best = min(
        float(subprocess.run([sys.executable, "-P", "-s", "-c", code], capture_output=True, text=True,
                             check=True).stdout.split()[0])
        for _ in range(5)
    )
    out = subprocess.run([sys.executable, "-P", "-s", "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.split()[1] == "False"
    assert best < 60, f"import took {best:.1f} ms"
