"""Registry at scale (docs/plan/registry-at-scale.md): the CloudFormation
importer over a whole ``CloudformationSchema.zip``, provisionable filter,
ownership defaults, list handlers needing a parent, ``skip_invalid``,
reserved snake names and Python binding collisions."""

from __future__ import annotations

import copy
import json
import zipfile
from pathlib import Path

import pytest

from buldoz_core.registry import Bundle
from buldoz_registry import BuildError, build, cfn_layer, cfn_overlay, layer_from_docs, load_cfn_sources
from buldoz_registry.__main__ import main

REPO = Path(__file__).resolve().parents[3]
CFN = REPO / "registry" / "upstream" / "cloudformation"


def _doc(type_name: str, **extra) -> dict:
    """A minimal provisionable CloudFormation schema."""
    doc = {
        "typeName": type_name,
        "description": "test",
        "properties": {"Name": {"type": "string"}, "Arn": {"type": "string"},
                       "Tags": {"type": "array", "items": {"$ref": "#/definitions/Tag"}}},
        "definitions": {"Tag": {"type": "object", "properties": {"Key": {"type": "string"},
                                                                 "Value": {"type": "string"}}}},
        "primaryIdentifier": ["/properties/Name"],
        "readOnlyProperties": ["/properties/Arn"],
        "createOnlyProperties": ["/properties/Name"],
        "tagging": {"taggable": True, "tagOnCreate": True, "permissions": ["x:TagResource"]},
        "handlers": {h: {"permissions": [f"x:{h.title()}Thing"]} for h in ("create", "read", "update", "delete",
                                                                           "list")},
    }
    doc.update(extra)
    return doc


def _zip(path: Path, docs: list[dict], **members: bytes) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for doc in docs:
            archive.writestr(doc["typeName"].lower().replace("::", "-") + ".json", json.dumps(doc))
        for name, data in members.items():
            archive.writestr(name, data)
    return path


# --------------------------------------------------------------------------- importer


def test_untaggable_derived_identity_is_owned_by_its_natural_key():
    overlay, _ = cfn_overlay(_doc("AWS::X::Named", tagging={"taggable": False}))
    assert overlay["ownership"] == {"strategy": "natural_key", "idempotency": "none"}
    assert overlay["identity"]["natural_key"] == [["Name"]]
    provider, _ = cfn_overlay(_doc("AWS::X::Assigned", tagging={"taggable": False},
                                   primaryIdentifier=["/properties/Arn"]))
    assert provider["ownership"]["strategy"] == "state_only"


def test_nested_tag_property_falls_back_and_says_why():
    doc = _doc("AWS::X::Nested", properties={
        "Name": {"type": "string"},
        "TagSpecifications": {"type": "array", "items": {"type": "object", "properties": {
            "ResourceType": {"type": "string"}, "Tags": {"type": "array", "items": {"type": "object"}}}}}})
    doc.pop("readOnlyProperties")
    doc["tagging"]["tagProperty"] = "/properties/TagSpecifications/*/Tags"
    overlay, notes = cfn_overlay(doc)
    assert overlay["ownership"]["strategy"] == "natural_key"
    assert any("not a top-level property" in n for n in notes)
    assert overlay["observe"]["selectors"] == ["by_ids"]


def test_pattern_properties_tags_are_a_map():
    doc = _doc("AWS::X::Mapped")
    doc["properties"]["Tags"] = {"patternProperties": {"^.+$": {"type": "string"}}, "additionalProperties": False}
    overlay, _ = cfn_overlay(doc)
    assert overlay["ownership"]["tag_format"] == "map"
    object_tags = _doc("AWS::X::Object")
    object_tags["properties"]["Tags"] = {"type": "object", "additionalProperties": {"type": "string"}}
    assert cfn_overlay(object_tags)[0]["ownership"]["tag_format"] == "map"


def test_list_handler_needing_a_parent_is_not_bulk():
    doc = _doc("AWS::X::Child")
    doc["properties"]["ParentId"] = {"type": "string"}
    doc["handlers"]["list"]["handlerSchema"] = {"properties": {"ParentId": {"type": "string"}},
                                                "required": ["ParentId"]}
    overlay, notes = cfn_overlay(doc)
    assert overlay["observe"] == {"bulk": False, "selectors": ["by_ids"], "tag_filter": "none",
                                  "list_operation": "x:ListThing", "read_operation": "x:ReadThing"}
    assert any("ParentId" in n for n in notes)
    free, _ = cfn_overlay(_doc("AWS::X::Free"))
    assert free["observe"]["bulk"] is True and free["observe"]["selectors"] == ["by_ids", "by_owner"]


def test_archive_import_skips_with_reasons_and_earlier_sources_win(tmp_path):
    no_create = _doc("AWS::X::Gone")
    no_create["handlers"] = {}
    no_read = _doc("AWS::X::Blind")
    no_read["handlers"].pop("read")
    nested = _doc("AWS::X::Deep", primaryIdentifier=["/properties/Conf/Id"])
    nested["properties"]["Conf"] = {"type": "object", "properties": {"Id": {"type": "string"}}}
    archive = _zip(tmp_path / "CloudformationSchema.zip",
                   [_doc("AWS::SQS::Queue", description="from the archive"), _doc("AWS::X::Ok"), no_create,
                    no_read, nested])
    imported, skipped = load_cfn_sources(CFN, archive)
    by_type = {o["type"]: (o, src) for o, src, _ in imported}
    assert by_type["aws:AWS::SQS::Queue"][1] == "cloudformation/aws-sqs-queue.json"  # pinned file wins
    assert by_type["aws:AWS::X::Ok"][1] == "CloudformationSchema.zip/aws-x-ok.json"
    assert skipped == {"aws:AWS::X::Blind": "no read handler",
                       "aws:AWS::X::Deep": "nested primaryIdentifier [['Conf', 'Id']] (identities key on "
                                           "top-level properties)",
                       "aws:AWS::X::Gone": "no create handler (non-provisionable)"}
    layer = cfn_layer(CFN, archive)
    assert layer.skipped == skipped
    result = build([layer], ns="aws", version="0", out_dir=tmp_path / "b")
    assert set(result.skipped) == set(skipped)
    assert len(Bundle.open(tmp_path / "b").types()) == 8


def test_archive_members_must_be_flat_json(tmp_path):
    archive = _zip(tmp_path / "bad.zip", [_doc("AWS::X::Ok")], **{"../evil.json": b"{}"})
    with pytest.raises(ValueError, match="unexpected member"):
        load_cfn_sources(archive)


# --------------------------------------------------------------------------- build


def test_skip_invalid_drops_generated_only_types_but_not_curated_ones():
    good, _ = cfn_overlay(_doc("AWS::X::Good"))
    bad, _ = cfn_overlay(_doc("AWS::X::Bad"))
    bad["create_only"].append(["Nope"])
    generated = layer_from_docs("generated", [(good, "good.json"), (bad, "bad.json")])
    with pytest.raises(BuildError):
        build([generated], ns="aws", version="0")
    result = build([generated], ns="aws", version="0", skip_invalid=True)
    assert list(result.entries) == ["aws:AWS::X::Good"]
    assert result.skipped["aws:AWS::X::Bad"][0].startswith("registry.build.unknown_path")
    assert "aws:AWS::X::Bad" not in result.provenance["entries"]
    curated = layer_from_docs("curated", [({"type": "aws:AWS::X::Bad", "timeouts": {"create": "PT1M"}},
                                           "Bad.yaml")])
    with pytest.raises(BuildError) as err:
        build([generated, curated], ns="aws", version="0", skip_invalid=True)
    assert {d.code for d in err.value.diagnostics} == {"registry.build.unknown_path"}


def test_reserved_and_keyword_top_level_names_get_an_underscore():
    doc = _doc("AWS::X::Reserved")
    doc["properties"].update({"Key": {"type": "string"}, "Address": {"type": "string"},
                              "Lambda": {"type": "string"}, "Nested": {"type": "object", "properties": {
                                  "Key": {"type": "string"}}}})
    overlay, _ = cfn_overlay(doc)
    entry = build([layer_from_docs("generated", [(overlay, "r.json")])], ns="aws", version="0").entries[
        "aws:AWS::X::Reserved"]
    assert entry["names"]["/Key"] == "key_" and entry["names"]["/Address"] == "address_"
    assert entry["names"]["/Lambda"] == "lambda_" and entry["names"]["/Nested/Key"] == "key"
    explicit = copy.deepcopy(overlay)
    explicit["names"] = {"/Name": "key"}
    with pytest.raises(BuildError) as err:
        build([layer_from_docs("generated", [(explicit, "r.json")])], ns="aws", version="0")
    assert {d.code for d in err.value.diagnostics} == {"registry.build.reserved_name"}


def test_binding_collisions_skip_every_type_involved():
    one, _ = cfn_overlay(_doc("AWS::Foo::Bar"))
    two, _ = cfn_overlay(_doc("AWS::FOO::Bar"))
    other, _ = cfn_overlay(_doc("AWS::Foo::Baz"))
    layer = layer_from_docs("generated", [(one, "1.json"), (two, "2.json"), (other, "3.json")])
    with pytest.raises(BuildError) as err:
        build([layer], ns="aws", version="0")
    assert {d.code for d in err.value.diagnostics} == {"registry.build.binding_collision"}
    result = build([layer], ns="aws", version="0", skip_invalid=True)
    assert list(result.entries) == ["aws:AWS::Foo::Baz"]
    assert "foo.Bar" in result.skipped["aws:AWS::FOO::Bar"][0]


def test_cli_archive_sources_and_skip_invalid(tmp_path, capsys):
    no_read = _doc("AWS::X::Blind")
    no_read["handlers"].pop("read")
    archive = _zip(tmp_path / "CloudformationSchema.zip", [_doc("AWS::X::Ok"), no_read])
    assert main(["build", "--ns", "aws", "--version", "0", "--out", str(tmp_path / "b"), "--skip-invalid",
                 f"generated:cfn:{CFN},{archive}"]) == 0
    out = capsys.readouterr()
    assert "skipped: aws:AWS::X::Blind: no read handler" in out.err
    assert len(Bundle.open(tmp_path / "b").types()) == 8
