"""IR-11 (type pinning) and the Registry validation layer of 01-ir.md,
against the fake bundle and a bundle with versioned types."""

from __future__ import annotations

import copy
import json

import pytest

import adapter
from conftest import SPECS, load_json

FAKE = SPECS / "fake-registry"
FAKE_ROOT = load_json(FAKE / "manifest.json")["root"]
H = "sha256:" + "0" * 64


def _ir(resources, *, registries=None):
    doc = {
        "ir_version": "0.1",
        "stack": "demo",
        "program": {"entry": "main.py", "sources_hash": H, "buldoz": "0.1.0", "python": "3.13"},
        "lock_hash": H,
        "registries": registries or {"fake": FAKE_ROOT},
        "backends": {"fake.main": {"kind": "fake", "config": {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}}},
        "resources": sorted(
            [{"backend": "fake.main", "origin": {"file": "main.py", "line": n + 1}, **r} for n, r in enumerate(resources)],
            key=lambda r: r["address"],
        ),
    }
    assert adapter.validate_ir(doc) == [], adapter.validate_ir(doc)
    return doc


def _codes(ir, bundles=None):
    return adapter.resolve_ir(ir, {"fake": str(FAKE)} if bundles is None else bundles)[1]


def test_valid_ir_resolves_without_diagnostics():
    ir = _ir([
        {"address": "named", "type": "fake:Named", "properties": {"Name": "n", "Target": "t"}},
        {"address": "rule", "type": "fake:Rule", "properties": {
            "ParentId": {"$t": "ref", "address": "parent", "path": ["Id"]}, "Port": 443, "Cidr": "10.0.0.0/8"}},
        {"address": "parent", "type": "fake:Parent", "properties": {"Name": "p"}},
        {"address": "tagged", "type": "fake:Tagged", "properties": {
            "Name": {"$t": "autoname", "prefix": "tagged", "suffix_len": 7},
            "Mode": {"$t": "cel", "src": "x + '1'", "env": {"x": "fast"}},
            "Tags": [{"Key": "arn", "Value": {"$t": "ref", "address": "named", "path": ["Arn"]}}]}},
    ])
    resolved, codes = adapter.resolve_ir(ir, {"fake": str(FAKE)})
    assert codes == []
    assert [n["type"] for n in resolved["resources"]] == [n["type"] for n in ir["resources"]]  # unversioned bundle: pinned to itself


@pytest.mark.parametrize(
    ("resource", "code"),
    [
        ({"address": "x", "type": "fake:Nope", "properties": {}}, "ir.unknown_type"),
        ({"address": "x", "type": "fake:Named", "properties": {"Bogus": 1}}, "ir.unknown_property"),
        ({"address": "x", "type": "fake:Named", "properties": {"Arn": "arn:x"}}, "ir.read_only_property"),
        ({"address": "x", "type": "fake:Rule", "properties": {"ParentId": "p", "Port": 1}}, "ir.required_missing"),
        ({"address": "x", "type": "fake:Named", "properties": {"Name": "n"}, "lifecycle": {"ignore_changes": [["Target"]]}},
         "ir.create_only_ignored"),
        ({"address": "x", "type": "fake:Opaque", "properties": {}, "lifecycle": {"ignore_changes": [["Nope"]]}},
         "ir.property_path_invalid"),
        ({"address": "x", "type": "fake:Opaque", "properties": {}, "sensitive_paths": [["Nope"]]},
         "ir.property_path_invalid"),
        ({"address": "x", "type": "fake:Opaque", "properties": {"Payload": {"$t": "cel", "src": "1 +", "env": {}}}},
         "ir.cel_invalid"),
    ],
    ids=["unknown-type", "unknown-property", "read-only", "required", "create-only-ignored", "ignore-path",
         "sensitive-path", "cel"],
)
def test_registry_layer_codes(resource, code):
    assert _codes(_ir([resource])) == [code]


def test_ref_path_must_exist_on_target():
    ir = _ir([
        {"address": "named", "type": "fake:Named", "properties": {"Name": "n"}},
        {"address": "user", "type": "fake:Opaque", "properties": {
            "Payload": {"$t": "ref", "address": "named", "path": ["NoSuchAttr"]}}},
    ])
    assert _codes(ir) == ["ir.ref_path_invalid"]


def test_ref_path_must_not_be_empty():
    """◆ (review of 12-18, DX audit E6): an empty path named the whole
    attribute map, which reached the provider as a dict. Refused in
    properties (also inside an interp or a cel env), lifecycle and outputs."""
    empty = {"$t": "ref", "address": "named", "path": []}
    ir = _ir([
        {"address": "named", "type": "fake:Named", "properties": {"Name": "n"}},
        {"address": "user", "type": "fake:Opaque", "properties": {"Payload": empty}},
        {"address": "other", "type": "fake:Tagged", "properties": {
            "Mode": {"$t": "interp", "parts": ["x-", empty]}},
         "lifecycle": {"replace_on": [empty]}},
    ])
    ir["outputs"] = {"whole": empty}
    assert adapter.validate_ir(ir) == []  # the shape allows it (ir.schema.json is shared with the front-ends)
    assert _codes(ir) == ["ir.ref_path_empty"]
    from buldoz_core.registry import Bundle
    from buldoz_engine.resolve import resolve

    _, diags = resolve(ir, {"fake": Bundle.open(str(FAKE))})
    assert sorted(tuple(map(str, d.path)) for d in diags if d.code == "ir.ref_path_empty") == [
        ("outputs", "whole"), ("resources", "1", "lifecycle", "replace_on", "0"),
        ("resources", "1", "properties", "Mode", "parts", "1"), ("resources", "2", "properties", "Payload")]


def test_registry_root_must_match_and_namespace_must_exist():
    ir = _ir([{"address": "x", "type": "fake:Opaque", "properties": {}}], registries={"fake": "sha256:" + "1" * 64})
    assert _codes(ir) == ["ir.registry_root_mismatch"]
    assert _codes(_ir([{"address": "x", "type": "fake:Opaque", "properties": {}}]), bundles={}) == ["ir.registry_missing"]


@pytest.fixture(scope="module")
def versioned(tmp_path_factory):
    """A bundle whose types carry versions, like ARM's: fake:One@1, fake:Two@1, fake:Two@2."""
    index = load_json(FAKE / "index.json")
    template = load_json(FAKE / "types" / (index["fake:Opaque"].split(":", 1)[1] + ".json"))
    out = tmp_path_factory.mktemp("versioned")
    entries = [{**copy.deepcopy(template), "type": t} for t in ("fake:One@1", "fake:Two@1", "fake:Two@2")]
    root = adapter.build_bundle(str(out), "fake", "v", entries)
    return out, root


def test_ir11_unversioned_ref_is_pinned(versioned):
    path, root = versioned
    ir = _ir([{"address": "a", "type": "fake:One", "properties": {}}], registries={"fake": root})
    resolved, codes = adapter.resolve_ir(ir, {"fake": str(path)})
    assert codes == [] and resolved["resources"][0]["type"] == "fake:One@1"


def test_ir11_several_versions_need_a_manifest_default(versioned):
    path, root = versioned
    ir = _ir([{"address": "a", "type": "fake:Two", "properties": {}}], registries={"fake": root})
    assert adapter.resolve_ir(ir, {"fake": str(path)})[1] == ["ir.type_version_ambiguous"]
    manifest = json.loads((path / "manifest.json").read_text())
    manifest["defaults"] = {"fake:Two": "fake:Two@2"}
    (path / "manifest.json").write_bytes(adapter.canonicalize(manifest))
    resolved, codes = adapter.resolve_ir(ir, {"fake": str(path)})
    assert codes == [] and resolved["resources"][0]["type"] == "fake:Two@2"


def test_ir11_explicit_version_must_exist(versioned):
    path, root = versioned
    ir = _ir([{"address": "a", "type": "fake:Two@9", "properties": {}}], registries={"fake": root})
    assert adapter.resolve_ir(ir, {"fake": str(path)})[1] == ["ir.unknown_type"]
