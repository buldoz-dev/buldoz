"""FN-07: the built-in buldoz:: functions catalog passes the shared vectors,
results byte-compared as JCS (20 § Catalog) — templatefile@1's among them
(FN6; its other FN-08 checks: test_fn08_templatefile.py). The same file is
run by every engine and every front-end's eager path."""

from __future__ import annotations

import re

import pytest

import adapter
from conftest import FIXTURES, SPECS, load_json

VECTORS = load_json(FIXTURES / "functions" / "vectors.json")
CASES = [(ref, i, case) for ref, cases in sorted(VECTORS["functions"].items()) for i, case in enumerate(cases)]


@pytest.mark.parametrize(("ref", "i", "case"), CASES, ids=[f"{ref.split('::')[1]}-{i}" for ref, i, _ in CASES])
def test_fn07_vector(ref, i, case):
    if "result" in case:
        got = adapter.call_function(ref, case["args"])
        assert adapter.canonicalize(got) == adapter.canonicalize(case["result"])
    else:
        with pytest.raises(adapter.Rejected) as refused:
            adapter.call_function(ref, case["args"])
        # the message names the argument (as a word: "s: …", "argument 's': …", "md5(s) takes …")
        assert re.search(rf"(?<![\w-]){re.escape(case['error']['argument'])}(?![\w-])", str(refused.value)), \
            str(refused.value)


def test_fn07_every_builtin_has_vectors():
    """Every function of the built-in bundle's source layer has vectors, both
    a result and a refusal; a case is {args, result | error} (a templatefile
    case where buldoz differs from Terraform on purpose adds a note)."""
    declared = {load_json(p)["function"] for p in (SPECS / "builtin-functions").glob("*.json")}
    assert declared == set(VECTORS["functions"])
    for ref, cases in VECTORS["functions"].items():
        assert any("result" in c for c in cases) and any("error" in c for c in cases), ref
        for case in cases:
            assert set(case) in ({"args", "result"}, {"args", "error"}, {"args", "result", "note"}), case
            assert "error" not in case or set(case["error"]) == {"argument", "reason"}, case


def test_fn07_jsonencode_is_jcs():
    value = {"z": [1.0, 1e21, "é"], "a": {"€": None, "😀": True}}
    text = adapter.call_function("buldoz::jsonencode@1", [value])
    assert text.encode("utf-8") == adapter.canonicalize(value)
    assert adapter.call_function("buldoz::jsondecode@1", [text]) == value | {"z": [1, 1e21, "é"]}


def test_fn07_yaml_round_trips():
    """yamlencode's output reads back as the value, through yamldecode."""
    value = {"s": ["true", "", "a: b", "line\nbreak", "#", "1e3", "ok"], "n": [1, 1.5, None, False],
             "m": {"k": {}, "l": []}, "x" * 1100: 1}
    assert adapter.call_function("buldoz::yamldecode@1",
                                 [adapter.call_function("buldoz::yamlencode@1", [value])]) == value


def test_fn07_errors_are_deterministic():
    for _ in range(2):
        with pytest.raises(adapter.Rejected) as refused:
            adapter.call_function("buldoz::cidrsubnet@1", ["10.0.0.0/16", 8, 300])
        assert str(refused.value) == "netnum: 300 does not fit in 8 new bits (0 to 255)"
