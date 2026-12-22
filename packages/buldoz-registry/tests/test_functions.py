"""Function entries in the registry build (20 § Function entry, 11 § Build
output): overlays, merge and overrides, provenance, rules, the bundle
(index keys, root, files), and the tfplugin GetFunctions mapping (v5, v6)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from buldoz_core import digest
from buldoz_core.registry import Bundle
from buldoz_engine.function_entries import function_entry, function_refs, type_refs
from buldoz_engine.plain import ProviderSchemas
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6
from buldoz_registry import BuildError, base_of, build, layer_from_docs, tfplugin_layer
from buldoz_registry.__main__ import main
from buldoz_registry.tfplugin import (
    load_recording,
    record,
    schemas_from_recording,
    tf_functions,
    write_recording,
)

REPO = Path(__file__).resolve().parents[3]
FAKE = REPO / "docs" / "specs" / "m0" / "fake-registry"
FUNCTIONS = REPO / "docs" / "specs" / "m0" / "fake-functions"
RANDOM = REPO / "registry" / "upstream" / "tfplugin" / "hashicorp-random-3.6.3.json"

CONCAT = {"function": "tfx::concat", "summary": "Joins strings.",
          "params": [{"name": "separator", "schema": {"type": "string"}},
                     {"name": "parts", "schema": {"type": "string"}, "variadic": True}],
          "return": {"schema": {"type": "string"}}}
UPPER = {"function": "tfx::upper", "params": [{"name": "s", "schema": {"type": "string"}}],
         "return": {"schema": {"type": "string"}}}


def _codes(exc: BuildError) -> list[str]:
    return sorted(d.code for d in exc.diagnostics)


def _fake_types():
    """The fake fixture's types as a curated layer (with its normalizer vectors)."""
    bundle = Bundle.open(FAKE)
    vectors = json.loads((FAKE / "normalizers" / "vectors.json").read_text("utf-8"))
    return layer_from_docs("curated", [(copy.deepcopy(bundle.entry(t)), f"{t}.json") for t in bundle.types()],
                           vectors)


# --------------------------------------------------------------------------- build


def test_functions_are_indexed_under_their_refs_and_covered_by_the_root(tmp_path):
    layer = layer_from_docs("curated", [(CONCAT, "concat.yaml"), (UPPER, "upper.yaml")])
    result = build([layer], ns="tfx", version="0", out_dir=tmp_path / "a")
    assert sorted(result.functions) == ["tfx::concat", "tfx::upper"] and result.entries == {}
    bundle = Bundle.open(tmp_path / "a", expected_root=result.root)
    assert function_refs(bundle.index) == ["tfx::concat", "tfx::upper"] and type_refs(bundle.index) == []
    assert bundle.index["tfx::concat"] == digest(CONCAT)
    assert (tmp_path / "a" / "functions" / f"{digest(CONCAT).split(':', 1)[1]}.json").is_file()
    assert function_entry(bundle, "tfx::concat") == CONCAT
    assert build([layer], ns="tfx", version="0").root == result.root  # without out_dir: the same root

    changed = layer_from_docs("curated", [({**CONCAT, "summary": "Joins."}, "concat.yaml"), (UPPER, "upper.yaml")])
    again = build([changed], ns="tfx", version="0", out_dir=tmp_path / "b")
    other = Bundle.open(tmp_path / "b")
    assert again.root != result.root  # the root covers function entries
    assert other.index["tfx::upper"] == bundle.index["tfx::upper"]  # only the changed entry's hash moved
    assert other.index["tfx::concat"] != bundle.index["tfx::concat"]


def test_types_and_functions_in_one_bundle_and_types_alone_unchanged(tmp_path):
    types = _fake_types()
    alone = build([types], ns="fake", version="0", out_dir=tmp_path / "t")
    # no functions: byte-identical to the fixture before functions (its types layer, FN5)
    assert alone.root == Bundle.open(FAKE).manifest["layers"][0]["hash"]
    assert not (tmp_path / "t" / "functions").exists()

    from buldoz_registry import load_layer

    both = build([types, load_layer("curated", FUNCTIONS)], ns="fake", version="0", out_dir=tmp_path / "b")
    bundle = Bundle.open(tmp_path / "b", expected_root=both.root)
    assert type_refs(bundle.index) == Bundle.open(FAKE).types()
    assert all(bundle.index[t] == Bundle.open(FAKE).index[t] for t in type_refs(bundle.index))
    assert function_refs(bundle.index) == ["fake::coalesce", "fake::concat", "fake::echo", "fake::parse_port",
                                           "fake::split"]
    provenance = json.loads((tmp_path / "b" / "provenance.json").read_text("utf-8"))
    assert provenance["entries"]["fake::concat"] == {
        "/": {"layer": "curated", "source": "concat.json"}, "/description": {"layer": "curated", "source": "concat.json"},
        "/params": {"layer": "curated", "source": "concat.json"}, "/return": {"layer": "curated", "source": "concat.json"},
        "/summary": {"layer": "curated", "source": "concat.json"}}


def test_overrides_and_provenance_follow_the_type_rules():
    generated = layer_from_docs("generated", [(CONCAT, "rec.json#functions/concat")])
    with pytest.raises(BuildError) as err:
        build([generated, layer_from_docs("curated", [({"function": "tfx::concat", "summary": "x"}, "c.yaml")])],
              ns="tfx", version="0")
    assert _codes(err.value) == ["registry.build.override_required"]
    base = base_of([generated], "tfx::concat", "summary")
    assert base == digest(CONCAT["summary"])
    curated = layer_from_docs("curated", [({"function": "tfx::concat", "summary": "Joins, curated.",
                                            "deprecated": "use tfx::join",
                                            "overrides": {"summary": {"base": base, "reason": "clearer"}}},
                                           "c.yaml")])
    result = build([generated, curated], ns="tfx", version="0")
    entry = result.functions["tfx::concat"]
    assert entry["summary"] == "Joins, curated." and entry["deprecated"] == "use tfx::join"
    assert entry["params"] == CONCAT["params"]
    prov = result.provenance["entries"]["tfx::concat"]
    assert prov["/summary"] == {"layer": "curated", "source": "c.yaml"}
    assert prov["/params"] == {"layer": "generated", "source": "rec.json#functions/concat"}


@pytest.mark.parametrize(("doc", "code"), [
    ({**CONCAT, "function": "tfx::concat@1"}, "registry.build.function_version"),
    ({**CONCAT, "params": [CONCAT["params"][1], CONCAT["params"][0]]}, "registry.build.function_signature"),
    ({**CONCAT, "params": [CONCAT["params"][0], CONCAT["params"][0]]}, "registry.build.function_signature"),
    ({**CONCAT, "function": "other::concat"}, "registry.build.overlay_invalid"),
    ({**CONCAT, "params": [{"name": "x", "schema": {"type": "date"}}]}, "registry.entry_invalid"),
    ({**CONCAT, "properties": {"/x": {}}}, "registry.build.overlay_invalid"),
    ({**CONCAT, "type": "tfx:Thing"}, "registry.build.overlay_invalid"),
    ({"type": "tfx::concat"}, "registry.build.overlay_invalid"),
    ({**CONCAT, "function": "tfx:concat"}, "registry.build.overlay_invalid"),
])
def test_function_rules_fail_the_build(doc, code):
    with pytest.raises(BuildError) as err:
        build([layer_from_docs("curated", [(doc, "f.yaml")])], ns="tfx", version="0")
    assert code in _codes(err.value)


def test_builtin_namespace_versions_every_function():
    entry = {**UPPER, "function": "buldoz::upper@1"}
    assert sorted(build([layer_from_docs("curated", [(entry, "f")])], ns="buldoz", version="0").functions) == \
        ["buldoz::upper@1"]
    with pytest.raises(BuildError) as err:
        build([layer_from_docs("curated", [({**UPPER, "function": "buldoz::upper"}, "f")])], ns="buldoz", version="0")
    assert _codes(err.value) == ["registry.build.function_version"]


def test_skip_invalid_drops_generated_only_functions_but_not_curated_ones():
    bad = {**CONCAT, "params": [CONCAT["params"][1], CONCAT["params"][0]]}
    generated = layer_from_docs("generated", [(bad, "g"), (UPPER, "u")])
    result = build([generated], ns="tfx", version="0", skip_invalid=True)
    assert sorted(result.functions) == ["tfx::upper"]
    assert result.skipped["tfx::concat"][0].startswith("registry.build.function_signature")
    curated = layer_from_docs("curated", [({"function": "tfx::concat", "description": "touched"}, "c")])
    with pytest.raises(BuildError):
        build([generated, curated], ns="tfx", version="0", skip_invalid=True)


def test_cli_show_and_base_take_function_refs(tmp_path, capsys):
    assert main(["build", "--ns", "fake", "--version", "0", "--out", str(tmp_path / "b"), f"curated:{FUNCTIONS}"]) == 0
    assert Bundle.open(tmp_path / "b").root == capsys.readouterr().out.strip()
    assert main(["show", "--ns", "fake", "--type", "fake::echo", f"curated:{FUNCTIONS}"]) == 0
    assert json.loads(capsys.readouterr().out)["function"] == "fake::echo"
    assert main(["base", "--ns", "fake", "--type", "fake::echo", "--point", "params", f"curated:{FUNCTIONS}"]) == 0
    assert capsys.readouterr().out.startswith("sha256:")


# --------------------------------------------------------------------------- tfplugin GetFunctions


def _signatures(pb, functions: dict, protocol: int) -> ProviderSchemas:
    schema = pb.GetProviderSchema.Response().SerializeToString()
    return ProviderSchemas(protocol, schema, functions=pb.GetFunctions.Response(functions=functions)
                           .SerializeToString())


@pytest.mark.parametrize(("pb", "protocol"), [(tf5, 5), (tf6, 6)])
def test_function_signatures_map_to_entries(pb, protocol):
    P = pb.Function.Parameter
    fn = pb.Function(
        parameters=[P(name="arn", type=b'"string"', description="An ARN.", allow_unknown_values=True),
                    P(name="opts", type=b'["object",{"a":"number","b":["set","bool"]},["b"]]', allow_null_value=True),
                    P(name="tags", type=b'["map","string"]'), P(name="anything", type=b'"dynamic"',
                                                              allow_null_value=True)],
        variadic_parameter=P(name="rest", type=b'["list","number"]'),
        summary="Parses.", description="Parses an ARN.", deprecation_message="use v2")
    getattr(fn, "return").type = b'["object",{"partition":"string","region":"string"}]'
    [(overlay, name)], skipped = tf_functions(_signatures(pb, {"arn_parse": fn}, protocol), ns="tfx")
    assert skipped == {} and name == "arn_parse"
    assert overlay == {
        "function": "tfx::arn_parse", "summary": "Parses.", "description": "Parses an ARN.", "deprecated": "use v2",
        "params": [
            {"name": "arn", "schema": {"type": "string"}, "description": "An ARN."},
            {"name": "opts", "schema": {"type": ["object", "null"], "properties": {
                "a": {"type": "number"}, "b": {"type": "array", "items": {"type": "boolean"}, "uniqueItems": True}}}},
            {"name": "tags", "schema": {"type": "object", "additionalProperties": {"type": "string"}}},
            {"name": "anything", "schema": {}},
            {"name": "rest", "schema": {"type": "array", "items": {"type": "number"}}, "variadic": True}],
        "return": {"schema": {"type": "object", "properties": {"partition": {"type": "string"},
                                                               "region": {"type": "string"}}}}}
    build([layer_from_docs("generated", [(overlay, name)])], ns="tfx", version="0")  # a valid entry


def test_unrepresentable_signatures_are_skipped_with_their_reason():
    P = tf6.Function.Parameter

    def fn(*params, ret=b'"string"'):
        f = tf6.Function(parameters=list(params))
        getattr(f, "return").type = ret
        return f

    out, skipped = tf_functions(_signatures(tf6, {
        "ok": fn(P(name="s", type=b'"string"')),
        "Bad-Name": fn(),
        "pair": fn(P(name="p", type=b'["tuple",["string","number"]]')),
        "noname": fn(P(name="", type=b'"string"')),
        "twice": fn(P(name="a", type=b'"string"'), P(name="a", type=b'"string"')),
        "badret": fn(ret=b'["tuple",[]]'),
    }, 6), ns="tfx")
    assert [n for _, n in out] == ["ok"]
    assert set(skipped) == {"tfx::Bad-Name", "tfx::pair", "tfx::noname", "tfx::twice", "tfx::badret"}
    assert "not snake_case" in skipped["tfx::Bad-Name"] and "pair/p: type" in skipped["tfx::pair"]
    assert "not an identifier" in skipped["tfx::noname"] and "two parameters" in skipped["tfx::twice"]


def test_no_getfunctions_answer_no_functions_and_errors_refuse():
    assert tf_functions(ProviderSchemas(6, tf6.GetProviderSchema.Response().SerializeToString()), ns="tfx") == \
        ([], {})
    errors = tf6.GetFunctions.Response(diagnostics=[tf6.Diagnostic(severity=tf6.Diagnostic.ERROR, summary="boom")])
    with pytest.raises(ValueError, match="GetFunctions answered errors"):
        tf_functions(ProviderSchemas(6, b"", functions=errors.SerializeToString()), ns="tfx")


def test_recording_carries_getfunctions_and_the_layer_builds_them(tmp_path):
    doc = load_recording(RANDOM)
    assert doc["GetFunctions"] == {}  # recorded from the live provider: it serves the RPC, declares none
    old = {k: v for k, v in doc.items() if k != "GetFunctions"}  # a recording made before functions
    assert schemas_from_recording(old).functions is None
    assert record(schemas_from_recording(old), provider=doc["provider"], version=doc["version"],
                  licence=doc["licence"]) == old

    fn = tf5.Function(parameters=[tf5.Function.Parameter(name="s", type=b'"string"')], summary="Upper.")
    getattr(fn, "return").type = b'"string"'
    schemas = schemas_from_recording(doc)
    schemas.functions = tf5.GetFunctions.Response(functions={"upper": fn}).SerializeToString()
    rec = record(schemas, provider=doc["provider"], version=doc["version"], licence=doc["licence"])
    assert rec["GetFunctions"] == {"functions": {"upper": {"parameters": [{"name": "s", "type": "string"}],
                                                           "return": {"type": "string"}, "summary": "Upper."}}}
    write_recording(tmp_path / "r.json.gz", rec)
    assert record(schemas_from_recording(load_recording(tmp_path / "r.json.gz")), provider=doc["provider"],
                  version=doc["version"], licence=doc["licence"]) == rec  # round trip, functions included

    layer = tfplugin_layer(tmp_path / "r.json.gz", ns="tfrandom")
    assert [o.source for o in layer.overlays if o.name == "tfrandom::upper"] == ["r.json.gz#functions/upper"]
    assert "GetFunctions" in layer.notice
    result = build([layer], ns="tfrandom", version="3.6.3", out_dir=tmp_path / "b")
    assert result.functions == {"tfrandom::upper": {"function": "tfrandom::upper", "summary": "Upper.",
                                                    "params": [{"name": "s", "schema": {"type": "string"}}],
                                                    "return": {"schema": {"type": "string"}}}}
    assert sorted(result.entries) == type_refs(Bundle.open(tmp_path / "b").index)
