"""FN-02 (engine half; the front-end's ``fe.sensitive_function_arg`` is FN5):
the IR ``fn`` tag validates against ir.schema.json; resolve refuses an
unknown function, an ambiguous version, a wrong arity, a literal argument
failing its schema and a sensitive argument, each with the call's origin and
its path; an unversioned ref is pinned at resolve; the call's ``origin`` is
stripped from the semantic hash (20 § IR: the call node)."""

from __future__ import annotations

import copy
import json

import pytest

import adapter
from conftest import SPECS, load_json

FAKE = SPECS / "fake-registry"
FAKE_ROOT = load_json(FAKE / "manifest.json")["root"]
BUILTIN_ROOT = adapter.builtin_functions_root()
H = "sha256:" + "0" * 64
AT = {"file": "main.py", "line": 12, "column": 9}


def fn(ref, *args, origin=AT):
    out = {"$t": "fn", "fn": ref, "args": list(args)}
    if origin:
        out["origin"] = origin
    return out


def _ir(*resources, registries=None, outputs=None):
    doc = {
        "ir_version": "0.1",
        "stack": "demo",
        "program": {"entry": "main.py", "sources_hash": H, "buldoz": "0.1.0", "python": "3.13"},
        "lock_hash": H,
        "registries": registries or {"fake": FAKE_ROOT, "buldoz": BUILTIN_ROOT},
        "backends": {"fake.main": {"kind": "fake", "config": {"partition": "fake", "account": "111122223333",
                                                              "region": "eu-west-3"}}},
        "resources": sorted([{"backend": "fake.main", "origin": {"file": "main.py", "line": n + 1}, **r}
                             for n, r in enumerate(resources)], key=lambda r: r["address"]),
    }
    if outputs:
        doc["outputs"] = outputs
    return doc


def _resolve(ir, bundles=None):
    from buldoz_core.registry import Bundle
    from buldoz_engine.resolve import resolve

    registries = {ns: Bundle.open(path) for ns, path in (bundles or {"fake": str(FAKE)}).items()}
    return resolve(ir, registries)


def opaque(payload, address="x"):
    return {"address": address, "type": "fake:Opaque", "properties": {"Payload": payload}}


# --------------------------------------------------------------------------- shape


def test_fn02_the_fn_tag_validates():
    ir = _ir(opaque({"a": fn("buldoz::sha256@1", "abc"), "b": fn("buldoz::cidrsubnet", "10.0.0.0/16", 8,
                                                                    fn("buldoz::jsondecode@1", "3", origin=None)),
                     "c": {"$t": "interp", "parts": ["x-", fn("fake::concat", "-", "a", "b")]},
                     "d": {"$t": "cel", "src": "v + 1", "env": {"v": fn("fake::parse_port", "80")}}}))
    assert adapter.validate_ir(ir) == []


@pytest.mark.parametrize("value", [
    {"$t": "fn", "fn": "buldoz::sha256@1"},  # no args
    {"$t": "fn", "fn": "buldoz:sha256", "args": []},  # a type ref, not a function ref
    {"$t": "fn", "fn": "buldoz::Sha256", "args": []},  # not snake_case
    {"$t": "fn", "fn": "buldoz::sha256@v1", "args": []},  # version is digits
    {"$t": "fn", "fn": "buldoz::sha256@1", "args": "abc"},
    {"$t": "fn", "fn": "buldoz::sha256@1", "args": [], "extra": 1},
    {"$t": "fn", "fn": "buldoz::sha256@1", "args": [], "origin": {"file": "main.py"}},  # origin needs a line
], ids=["no-args", "type-ref", "case", "version", "args-not-array", "extra-key", "origin"])
def test_fn02_malformed_fn_is_a_shape_error(value):
    assert {d["code"] for d in adapter.validate_ir(_ir(opaque(value)))} == {"ir.schema"}


def test_fn02_refs_in_args_are_graph_checked():
    ir = _ir(opaque(fn("buldoz::sha256@1", {"$t": "ref", "address": "nope", "path": ["Id"]})))
    assert {d["code"] for d in adapter.validate_ir(ir)} == {"ir.ref_unknown_address"}
    cycle = _ir(opaque(fn("buldoz::sha256@1", {"$t": "ref", "address": "y", "path": ["Payload"]}), "x"),
                opaque(fn("buldoz::sha256@1", {"$t": "ref", "address": "x", "path": ["Payload"]}), "y"))
    assert {d["code"] for d in adapter.validate_ir(cycle)} == {"ir.cycle"}


# --------------------------------------------------------------------------- resolve


def test_fn02_unversioned_ref_is_pinned():
    ir = _ir(opaque({"a": fn("buldoz::sha256", "abc"), "n": [fn("buldoz::cidrhost", "10.0.0.0/8", 1)]}))
    resolved, diags = _resolve(ir)
    assert diags == []
    payload = resolved["resources"][0]["properties"]["Payload"]
    assert payload["a"]["fn"] == "buldoz::sha256@1" and payload["n"][0]["fn"] == "buldoz::cidrhost@1"
    assert ir["resources"][0]["properties"]["Payload"]["a"]["fn"] == "buldoz::sha256"  # the input is untouched


@pytest.mark.parametrize(("value", "code", "path"), [
    (fn("buldoz::nope", "x"), "ir.unknown_function", ["fn"]),
    (fn("buldoz::sha256@9", "x"), "ir.unknown_function", ["fn"]),
    (fn("buldoz::sha256@1"), "ir.fn_arity", ["args"]),
    (fn("buldoz::sha256@1", "a", "b"), "ir.fn_arity", ["args"]),
    (fn("buldoz::cidrsubnet@1", "10.0.0.0/16", "8", 1), "ir.fn_arg_type", ["args", 1]),
    (fn("buldoz::hmac@1", "sha512", "k", "m"), "ir.fn_arg_type", ["args", 0]),
    (fn("buldoz::sha256@1", {"$t": "secret", "ref": "ssm:/demo/db"}), "ir.fn_sensitive_arg", ["args", 0]),
    (fn("buldoz::sha256@1", {"$t": "interp", "parts": ["p=", {"$t": "secret", "ref": "env:PW"}]}),
     "ir.fn_sensitive_arg", ["args", 0]),
], ids=["unknown", "unknown-version", "too-few", "too-many", "arg-type", "arg-enum", "secret", "secret-in-interp"])
def test_fn02_registry_layer_codes(value, code, path):
    ir = _ir(opaque({"k": value}))
    if "secret" in json.dumps(value):
        ir["backends"]["aws.default"] = {"kind": "aws", "config": {}}
    _, diags = _resolve(ir)
    assert [(d.code, list(d.path), d.origin) for d in diags] == \
        [(code, ["resources", 0, "properties", "Payload", "k", *path], AT)]


def test_fn02_nested_call_is_checked_with_its_own_origin():
    inner = fn("buldoz::sha256@1", 1, origin={"file": "lib.py", "line": 3})
    _, diags = _resolve(_ir(opaque(fn("buldoz::base64encode@1", inner))))
    assert [(d.code, list(d.path), d.origin) for d in diags] == [
        ("ir.fn_arg_type", ["resources", 0, "properties", "Payload", "args", 0, "args", 0],
         {"file": "lib.py", "line": 3})]


def test_fn02_without_a_call_origin_the_node_origin_is_used():
    _, diags = _resolve(_ir(opaque(fn("buldoz::sha256@1", origin=None))))
    assert [(d.code, d.origin) for d in diags] == [("ir.fn_arity", {"file": "main.py", "line": 1})]


def test_fn02_sensitive_attribute_refs_are_refused():
    secretive = {"address": "s", "type": "fake:Secretive", "properties": {"Owner": "o"}}
    marked = {"address": "m", "type": "fake:Opaque", "properties": {"Payload": "v"}, "sensitive_paths": [["Payload"]]}
    ir = _ir(secretive, marked, opaque({
        "registry": fn("buldoz::sha256@1", {"$t": "ref", "address": "s", "path": ["Password"]}),
        "program": fn("buldoz::jsonencode@1", {"$t": "ref", "address": "m", "path": ["Payload"]}),
        "plain": fn("buldoz::sha256@1", {"$t": "ref", "address": "s", "path": ["Owner"]}),
        "declassified": fn("buldoz::sha256@1", {"$t": "nonsensitive",
                                                 "v": {"$t": "ref", "address": "s", "path": ["Password"]}}),
    }))
    _, diags = _resolve(ir)
    assert sorted((d.code, d.path[-3]) for d in diags) == [("ir.fn_sensitive_arg", "program"),
                                                           ("ir.fn_sensitive_arg", "registry")]


def test_fn02_calls_in_lifecycle_and_outputs_are_checked():
    node = {**opaque("p"), "lifecycle": {"replace_on": [fn("buldoz::sha256@1")]}}
    _, diags = _resolve(_ir(node, outputs={"o": fn("buldoz::nope@1")}))
    assert sorted((d.code, d.path[0]) for d in diags) == [("ir.fn_arity", "resources"),
                                                          ("ir.unknown_function", "outputs")]


def test_fn02_the_ir_pins_the_builtin_bundle():
    ir = _ir(opaque(fn("buldoz::sha256@1", "x")), registries={"fake": FAKE_ROOT})
    _, diags = _resolve(ir)
    assert [(d.code, list(d.path)) for d in diags] == [("ir.registry_root_mismatch", ["registries", "buldoz"])]
    ir["registries"]["buldoz"] = H
    assert [d.code for d in _resolve(ir)[1]] == ["ir.registry_root_mismatch"]


def test_fn02_provider_functions_resolve_against_their_bundle(fake_with_functions):
    root, path = fake_with_functions
    registries = {"fake": root, "buldoz": BUILTIN_ROOT}
    ok = _ir(opaque({"c": fn("fake::concat", "-"), "v": fn("fake::concat", "-", "a", "b", "c"),
                     "n": fn("fake::coalesce", None, "x")}), registries=registries)
    resolved, diags = _resolve(ok, {"fake": path})
    assert diags == [] and resolved["resources"][0]["properties"]["Payload"]["v"]["fn"] == "fake::concat"
    bad = _ir(opaque({"a": fn("fake::concat"), "t": fn("fake::concat", "-", 1), "u": fn("fake::nope"),
                      "v": fn("fake::concat@1", "-")}), registries=registries)
    assert sorted((d.code, d.path[-2] if d.code == "ir.fn_arg_type" else d.path[-2]) for d in _resolve(
        bad, {"fake": path})[1]) == [("ir.fn_arg_type", "args"), ("ir.fn_arity", "a"),
                                     ("ir.unknown_function", "u"), ("ir.unknown_function", "v")]


def test_fn02_ambiguous_version(tmp_path):
    """A built-in bundle with two versions of a function and no default: the
    unversioned ref is ambiguous; with ``manifest.defaults`` it pins there."""
    layer = tmp_path / "layer"
    layer.mkdir()
    for v in (1, 2):
        entry = {**load_json(SPECS / "builtin-functions" / "sha256.json"), "function": f"buldoz::sha256@{v}"}
        (layer / f"sha256-{v}.json").write_text(json.dumps(entry))
    root = adapter.registry_build([("curated", str(layer))], ns="buldoz", version="0", out_dir=str(tmp_path / "b"))
    bundles = {"fake": str(FAKE), "buldoz": str(tmp_path / "b")}
    ir = _ir(opaque(fn("buldoz::sha256", "x")), registries={"fake": FAKE_ROOT, "buldoz": root})
    _, diags = _resolve(ir, bundles)
    assert [(d.code, d.origin) for d in diags] == [("ir.fn_version_ambiguous", AT)]
    manifest = load_json(tmp_path / "b" / "manifest.json")
    (tmp_path / "b" / "manifest.json").write_text(json.dumps({**manifest, "defaults": {"buldoz::sha256":
                                                                                       "buldoz::sha256@2"}}))
    resolved, diags = _resolve(ir, bundles)
    assert diags == [] and resolved["resources"][0]["properties"]["Payload"]["fn"] == "buldoz::sha256@2"


# --------------------------------------------------------------------------- semantic hash


def test_fn02_call_origin_is_stripped_from_the_semantic_hash():
    a = _ir(opaque({"k": fn("buldoz::sha256@1", fn("buldoz::md5@1", "x"))}))
    b = copy.deepcopy(a)
    b["resources"][0]["properties"]["Payload"]["k"]["origin"] = {"file": "other.py", "line": 99}
    del b["resources"][0]["properties"]["Payload"]["k"]["args"][0]["origin"]
    assert adapter.semantic_hash(a) == adapter.semantic_hash(b)
    c = copy.deepcopy(a)
    c["resources"][0]["properties"]["Payload"]["k"]["args"][0]["args"] = ["y"]
    assert adapter.semantic_hash(a) != adapter.semantic_hash(c)
    # an "origin" key inside a literal is data, not a call site
    d = _ir(opaque({"$t": "lit", "v": {"$t": "fn", "origin": 1}}))
    e = _ir(opaque({"$t": "lit", "v": {"$t": "fn", "origin": 2}}))
    assert adapter.semantic_hash(d) != adapter.semantic_hash(e)
