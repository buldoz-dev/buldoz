"""IR-01 … IR-12 (07-conformance.md § A), data-driven from fixtures/ir."""

import copy
import json
import re

import jsonpatch
import pytest

import adapter
from conftest import FIXTURES, SPECS, load_json

CASES = load_json(FIXTURES / "ir" / "cases.json")["cases"]
BASES = {p.stem: load_json(p) for p in (FIXTURES / "ir" / "base").glob("*.json")}


@pytest.mark.parametrize("case", CASES, ids=[f"{c['test']}:{c['id']}" for c in CASES])
def test_ir_case(case):
    doc = jsonpatch.apply_patch(copy.deepcopy(BASES[case["base"]]), case["patch"])
    diagnostics = adapter.validate_ir(doc)
    codes = sorted({d["code"] for d in diagnostics})
    assert codes == case["expect"], diagnostics


def test_ir01_doc_example_is_the_fixture_and_valid():
    """IR-01: every example in 01-ir.md validates (base/example.json is that example)."""
    md = (SPECS / "01-ir.md").read_text("utf-8")
    example = json.loads(re.search(r"## Example\n\n```json\n(.*?)```", md, re.DOTALL).group(1))
    assert example == BASES["example"]
    assert adapter.validate_ir(example) == []


def test_not_an_object():
    assert [d["code"] for d in adapter.validate_ir([1, 2])] == ["ir.not_object"]


def test_duplicate_address_names_both_origins():
    """IR-02: the diagnostic carries the second origin and relates the first."""
    doc = copy.deepcopy(BASES["full"])
    dup = copy.deepcopy(doc["resources"][3])
    dup["origin"] = {"file": "other.py", "line": 99}
    doc["resources"].insert(4, dup)
    [diag] = [d for d in adapter.validate_ir(doc) if d["code"] == "ir.duplicate_address"]
    assert diag["origin"] == {"file": "other.py", "line": 99}
    assert diag["related"] == [{"file": "net.py", "line": 3}]


def test_cycle_message_lists_the_cycle():
    """IR-04: error listing the cycle."""
    doc = copy.deepcopy(BASES["full"])
    doc["resources"][3]["lifecycle"]["depends_on"] = ["app/fn"]
    [diag] = [d for d in adapter.validate_ir(doc) if d["code"] == "ir.cycle"]
    assert "app/fn -> net/vpc -> app/fn" in diag["message"]


class TestSemanticHash:
    """IR-08: ignores program, diagnostics, origin and key order; changes with any property."""

    def test_ignores_provenance_and_order(self):
        base = BASES["full"]
        other = copy.deepcopy(base)
        other["program"]["sources_hash"] = "sha256:" + "f" * 64
        other["diagnostics"] = []
        for node in other["resources"]:
            node["origin"] = {"file": "moved.py", "line": 1}
        reordered = {k: other[k] for k in reversed(list(other))}
        assert adapter.semantic_hash(reordered) == adapter.semantic_hash(base)

    def test_changes_with_a_property(self):
        base = BASES["full"]
        other = copy.deepcopy(base)
        other["resources"][3]["properties"]["CidrBlock"] = "10.1.0.0/16"
        assert adapter.semantic_hash(other) != adapter.semantic_hash(base)

    def test_literal_origin_key_is_kept(self):
        """Only node-level origin is dropped, never a property named 'origin'."""
        base = BASES["full"]
        other = copy.deepcopy(base)
        other["resources"][3]["properties"]["origin"] = "user data"
        assert adapter.semantic_hash(other) != adapter.semantic_hash(base)


@pytest.mark.skip(reason="IR-11 needs the registry (type pinning at resolve): build-order step 5/7")
def test_ir11_unversioned_type_pinned():
    pass
