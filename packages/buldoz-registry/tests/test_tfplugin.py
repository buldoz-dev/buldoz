"""tfplugin schemas → generated layer: mapping corners (handmade schemas),
recordings, the CLI. RG-11…13 (conformance/plain/test_generated_layer.py)
cover the fake's schema and the recorded hashicorp/random."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from buldoz_core.registry import Bundle
from buldoz_engine.plain import ProviderSchemas
from buldoz_provider import cty
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6
from buldoz_registry import build, implied_type, layer_from_docs, tf_overlays
from buldoz_registry.__main__ import main
from buldoz_registry.tfplugin import (
    load_recording,
    record,
    schemas_from_recording,
    strip_optional,
    write_recording,
)

REPO = Path(__file__).resolve().parents[3]
RANDOM = REPO / "registry" / "upstream" / "tfplugin" / "hashicorp-random-3.6.3.json"

A = tf6.Schema.Attribute
NB = tf6.Schema.NestedBlock


def _schemas(resources: dict[str, tf6.Schema], *, identities: dict | None = None, lists: dict | None = None,
             protocol: int = 6) -> ProviderSchemas:
    response = tf6.GetProviderSchema.Response(resource_schemas=resources, list_resource_schemas=lists or {})
    identity = tf6.GetResourceIdentitySchemas.Response(identity_schemas=identities).SerializeToString() \
        if identities is not None else b""
    return ProviderSchemas(protocol, response.SerializeToString(), b"", identity)


def _one(schema: tf6.Schema, **kwargs) -> tuple[dict, list[str]]:
    [(overlay, _, notes)], skipped = tf_overlays(_schemas({"x_thing": schema}, **kwargs), ns="tfx")
    assert skipped == {}
    return overlay, notes


def _block(*attrs: A, blocks: tuple = ()) -> tf6.Schema:
    return tf6.Schema(version=1, block=tf6.Schema.Block(attributes=list(attrs), block_types=list(blocks)))


ID = A(name="id", type=b'"string"', computed=True)
TAGS = A(name="tags", type=b'["map","string"]', optional=True)
CHILD = tf6.Schema.Block(attributes=[A(name="name", type=b'"string"', required=True),
                                     A(name="arn", type=b'"string"', computed=True),
                                     A(name="token", type=b'"string"', optional=True, sensitive=True)])


def test_nested_blocks_flags_on_element_paths_and_required_blocks():
    overlay, notes = _one(_block(ID, blocks=(
        NB(type_name="rule", block=CHILD, nesting=NB.LIST, min_items=1, max_items=3),
        NB(type_name="grant", block=CHILD, nesting=NB.SET),
        NB(type_name="config", block=CHILD, nesting=NB.SINGLE),
    )))
    assert notes == []
    props = overlay["schema"]["properties"]
    assert props["rule"]["minItems"] == 1 and props["rule"]["maxItems"] == 3
    assert props["grant"]["uniqueItems"] is True and props["config"]["type"] == "object"
    assert props["config"]["required"] == ["name"] and overlay["schema"]["required"] == ["rule"]
    assert overlay["read_only"] == [["id"], ["rule", "*", "arn"], ["grant", "*", "arn"], ["config", "arn"]]
    assert overlay["properties"]["/rule/*/token"] == {"sensitive": True}
    build([layer_from_docs("generated", [(overlay, "x")])], ns="tfx", version="0")  # paths resolve


def test_map_blocks_tuples_and_dynamic_list_blocks_are_noted():
    dyn = tf6.Schema.Block(attributes=[A(name="v", type=b'"dynamic"', optional=True)])
    overlay, notes = _one(_block(ID, A(name="pair", type=b'["tuple",["string","number"]]', optional=True), blocks=(
        NB(type_name="by_name", block=CHILD, nesting=NB.MAP),
        NB(type_name="anything", block=dyn, nesting=NB.LIST),
    )))
    props = overlay["schema"]["properties"]
    assert props["by_name"]["additionalProperties"]["properties"]["arn"] == {"type": "string"}
    assert props["pair"] == {"type": "array"}
    assert any("/by_name: map nesting" in n for n in notes)
    assert any("/pair: tuple type" in n for n in notes)
    assert any("implied cty type not representable" in n for n in notes)  # the tuple
    assert overlay["read_only"] == [["id"]]  # nothing under the map block

    overlay, notes = _one(_block(ID, blocks=(NB(type_name="anything", block=dyn, nesting=NB.LIST),)))
    assert notes == ["implied cty type differs from the provider's (a list or map block holding dynamic "
                     "attributes is dynamic on the wire)"]


def test_tfplugin6_nested_attributes_and_write_only():
    obj = tf6.Schema.Object(nesting=tf6.Schema.Object.LIST, attributes=[
        A(name="port", type=b'"number"', required=True), A(name="state", type=b'"string"', computed=True)])
    overlay, notes = _one(_block(ID, A(name="ports", nested_type=obj, optional=True),
                                 A(name="password_wo", type=b'"string"', optional=True, sensitive=True,
                                   write_only=True)))
    assert notes == []
    assert overlay["schema"]["properties"]["ports"] == {"type": "array", "items": {
        "type": "object", "properties": {"port": {"type": "number"}, "state": {"type": "string"}},
        "required": ["port"]}}
    assert ["ports", "*", "state"] in overlay["read_only"]
    assert overlay["write_only"] == [["password_wo"]]
    assert overlay["properties"]["/password_wo"] == {"sensitive": True}
    assert implied_type(overlay["schema"]).attrs["ports"] == cty.ListType(
        cty.object_type({"port": cty.NUMBER, "state": cty.STRING}))


def test_tags_ownership_and_list_tag_filter():
    with_tags = tf6.Schema(block=tf6.Schema.Block(attributes=[TAGS]))
    without = tf6.Schema(block=tf6.Schema.Block(attributes=[A(name="region", type=b'"string"', optional=True)]))
    overlay, _ = _one(_block(ID, TAGS), lists={"x_thing": with_tags})
    assert overlay["ownership"] == {"strategy": "tags", "tag_property": ["tags"], "tag_format": "map",
                                    "tag_on_create": True, "tag_api": "inline", "idempotency": "none"}
    assert overlay["observe"] == {"bulk": True, "selectors": ["by_ids", "by_owner"], "tag_filter": "server"}
    overlay, _ = _one(_block(ID, TAGS), lists={"x_thing": without})
    assert overlay["observe"]["tag_filter"] == "client"
    overlay, _ = _one(_block(ID, TAGS))
    assert overlay["observe"] == {"bulk": False, "selectors": ["by_ids"], "tag_filter": "none"}
    # computed-only or not a map of strings: no tags
    overlay, _ = _one(_block(ID, A(name="tags", type=b'["map","string"]', computed=True)))
    assert overlay["ownership"]["strategy"] == "state_only"
    overlay, _ = _one(_block(ID, A(name="tags", type=b'["list","string"]', optional=True)))
    assert overlay["ownership"]["strategy"] == "state_only"


def test_identity_from_the_identity_schema_when_there_is_no_id():
    ident = tf6.ResourceIdentitySchema(identity_attributes=[
        tf6.ResourceIdentitySchema.IdentityAttribute(name="account_id", type=b'"string"', optional_for_import=True),
        tf6.ResourceIdentitySchema.IdentityAttribute(name="name", type=b'"string"', required_for_import=True),
        tf6.ResourceIdentitySchema.IdentityAttribute(name="zone", type=b'"string"', required_for_import=True),
    ])
    required = _block(A(name="name", type=b'"string"', required=True))
    overlay, notes = _one(required, identities={"x_thing": ident})
    assert overlay["identity"] == {"primary": [["name"]], "location": "regional", "assigned": "derived",
                                   "natural_key": [["name"]]}
    assert overlay["ownership"] == {"strategy": "natural_key", "idempotency": "none"}
    assert notes == ["identity schema attributes ['zone'] are not resource attributes, left out of the identity"]
    computed = _block(A(name="name", type=b'"string"', optional=True, computed=True))
    overlay, _ = _one(computed, identities={"x_thing": ident})
    assert overlay["identity"]["assigned"] == "provider" and "natural_key" not in overlay["identity"]
    # id wins over the identity schema (what SDKv2 resources read by)
    overlay, _ = _one(_block(ID, A(name="name", type=b'"string"', required=True)), identities={"x_thing": ident})
    assert overlay["identity"]["primary"] == [["id"]]
    _, skipped = tf_overlays(_schemas({"x_thing": _block(A(name="name", type=b'"string"', required=True))}),
                             ns="tfx")
    assert list(skipped) == ["tfx:x_thing"]


def test_protocol5_schemas_and_error_answers():
    schema = tf5.Schema(block=tf5.Schema.Block(attributes=[tf5.Schema.Attribute(name="id", type=b'"string"',
                                                                                 computed=True)]))
    response = tf5.GetProviderSchema.Response(resource_schemas={"x_thing": schema})
    [(overlay, _, _)], _ = tf_overlays(ProviderSchemas(5, response.SerializeToString()), ns="tfx")
    assert overlay["read_only"] == [["id"]]
    bad = tf5.GetProviderSchema.Response(diagnostics=[tf5.Diagnostic(severity=tf5.Diagnostic.ERROR, summary="no")])
    with pytest.raises(ValueError, match="answered errors"):
        tf_overlays(ProviderSchemas(5, bad.SerializeToString()), ns="tfx")


def test_implied_type_inverse_mapping():
    assert implied_type({"type": "object", "properties": {"m": {"type": "object", "additionalProperties": {}},
                                                          "o": {"type": "object", "properties": {}},
                                                          "any": {}, "n": {"type": "integer"}}}) == \
        cty.object_type({"m": cty.MapType(cty.DYNAMIC), "o": cty.object_type({}), "any": cty.DYNAMIC,
                         "n": cty.NUMBER})
    with pytest.raises(ValueError, match="tuple"):
        implied_type({"type": "array"})
    optional = cty.parse_type(b'["object",{"a":"string","b":"number"},["b"]]')
    assert strip_optional(optional) == cty.object_type({"a": cty.STRING, "b": cty.NUMBER}) != optional


def test_recordings_are_deterministic_and_gzip(tmp_path):
    doc = load_recording(RANDOM)
    write_recording(tmp_path / "r.json.gz", doc)
    first = (tmp_path / "r.json.gz").read_bytes()
    write_recording(tmp_path / "r.json.gz", doc)
    assert (tmp_path / "r.json.gz").read_bytes() == first and load_recording(tmp_path / "r.json.gz") == doc
    write_recording(tmp_path / "r.json", doc)
    assert (tmp_path / "r.json").read_bytes() == RANDOM.read_bytes()  # the checked-in file is this format
    with pytest.raises(ValueError, match="licence"):
        record(schemas_from_recording(doc), provider="p", version="1", licence="")
    with pytest.raises(ValueError, match="not a tfplugin recording"):
        schemas_from_recording({**doc, "recording": 2})


def test_cli_build_and_overlay(tmp_path, capsys):
    out = tmp_path / "bundle"
    assert main(["build", "--ns", "tfrandom", "--version", "3.6.3", "--out", str(out),
                 f"generated:tfplugin:{RANDOM}"]) == 0
    printed = capsys.readouterr()
    assert printed.out.strip() == Bundle.open(out).root and "skipped: tfrandom:random_bytes" in printed.err
    assert (out / "NOTICE.md").is_file()
    base = tmp_path / "base.json"
    base.write_text(json.dumps({"kind": "tfrandom", "identity_config": [], "ownership_codec": {
        "keys": {"managed_by": "buldoz:managed-by", "stack": "buldoz:stack", "address": "buldoz:address"}},
        "types": {"tfrandom:random_pet": {"max_inflight_note": "curated"}}}))
    assert main(["overlay", "--bundle", str(out), "--base", str(base), "--out", str(tmp_path / "tfrandom.json")]) == 0
    overlay = json.loads((tmp_path / "tfrandom.json").read_text())
    assert overlay["types"]["tfrandom:random_pet"] == {"tf_type": "random_pet", "identity": ["id"],
                                                       "max_inflight_note": "curated"}
    base.write_text(json.dumps({"kind": "other", "identity_config": [], "ownership_codec": {}}))
    assert main(["overlay", "--bundle", str(out), "--base", str(base), "--out", str(tmp_path / "x.json")]) == 1
    assert "not a other:<tf type> type ref" in capsys.readouterr().err
    assert main(["record", "--source", "s", "--version", "1", "--licence", "MPL-2.0", "--out",
                 str(tmp_path / "r.json"), "--"]) == 2
    with pytest.raises(SystemExit):
        main(["build", "--ns", "x", "--version", "0", "--out", str(tmp_path / "y"), f"curated:tfplugin:{RANDOM}"])


def test_backend_defaults_of_an_aws_provider_reach_the_manifest(tmp_path, capsys):
    """#40, 11 § Build output: a generated layer from a provider named `aws`
    carries `backend_defaults: {partition: aws}` (front-ends default a tfaws
    backend's partition to it, not to the namespace); another provider's
    carries none; `--backend-default` sets or overrides a key."""
    doc = load_recording(RANDOM)
    aws = tmp_path / "aws.json"
    write_recording(aws, {**doc, "provider": "registry.opentofu.org/hashicorp/aws"})

    def manifest(name: str, *args: str) -> dict:
        out = tmp_path / name
        assert main(["build", "--ns", "tfx", "--version", "1", "--out", str(out), *args]) == 0, capsys.readouterr()
        return json.loads((out / "manifest.json").read_text())

    assert manifest("aws", f"generated:tfplugin:{aws}")["backend_defaults"] == {"partition": "aws"}
    assert "backend_defaults" not in manifest("random", f"generated:tfplugin:{RANDOM}")
    assert manifest("gov", "--backend-default", "partition=aws-us-gov", "--backend-default", "region=us-gov-west-1",
                    f"generated:tfplugin:{aws}")["backend_defaults"] == {"partition": "aws-us-gov",
                                                                         "region": "us-gov-west-1"}
    assert Bundle.open(tmp_path / "aws").root == Bundle.open(tmp_path / "random").root  # outside the root
    with pytest.raises(SystemExit, match="KEY=VALUE"):
        main(["build", "--ns", "tfx", "--version", "1", "--out", str(tmp_path / "bad"), "--backend-default", "x",
              f"generated:tfplugin:{RANDOM}"])
