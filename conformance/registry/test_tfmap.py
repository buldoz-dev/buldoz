"""RG-15, RG-16 (07 § Registry): the Terraform map of a bundle (11 §
Terraform map, tfmap.schema.json; docs/plan/tf-convert.md build step C1).

RG-15: ``bdz-registry build --tfmap`` compiles per-type files (``generated:``
/ ``curated:`` parts) into ``tfmap.json``, listed in the manifest's
``files`` and outside the root; the semantic rules of the schema are
checked against the bundle's entries; the Terraform half of
``classic_aliases`` is generated from it, and a hand alias it contradicts
fails the build.

RG-16: the fake's plain twin (the fake provider over tfplugin6, types
``fake_<type>``) has a recorded schema (docs/specs/m0/fake-plain), equal to
the twin's live answers; the fake bundle's tfmap (sources in
docs/specs/m0/fake-tfmap) maps every recorded attribute of every twin type,
its ``generated:`` parts are the identity draft the recording and the fake
bundle give, and rebuilding the fixture with it gives the fixture's root
and ``tfmap.json``.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest
import yaml

import buldoz_fake
from buldoz_core.hashing import digest_bytes
from buldoz_core.registry import Bundle
from buldoz_registry import BuildError, build, layer_from_docs, load_tfmap, tfmap_from_docs
from buldoz_registry.__main__ import main as registry_main
from buldoz_registry.tfmap import merge_parts
from conftest import SPECS, load_json

FAKE = SPECS / "fake-registry"
FAKE_TFMAP = SPECS / "fake-tfmap"
RECORDING = SPECS / "fake-plain" / "recording.json"
OVERLAY = json.loads((Path(buldoz_fake.__file__).parent / "overlays" / "fake.json").read_text("utf-8"))
TWIN = {spec["tf_type"]: native for native, spec in OVERLAY["types"].items()}  # fake_tagged → fake:Tagged


def _fake_entries() -> dict[str, dict]:
    bundle = Bundle.open(FAKE)
    return {t: bundle.entry(t) for t in bundle.types()}


def _fake_layer():
    return layer_from_docs("curated", [(e, f"{t.split(':')[1]}.json") for t, e in _fake_entries().items()],
                           vectors=load_json(FAKE / "normalizers" / "vectors.json")["normalizers"])


def _build(tmp_path: Path, docs, *, out: str = "bundle", skip_invalid: bool = False, layers=None):
    source = tfmap_from_docs("buldoz/fake", docs)
    return build(layers or [_fake_layer()], ns="fake", version="0", out_dir=tmp_path / out, tfmap=source,
                 skip_invalid=skip_invalid)


def _codes(exc: pytest.ExceptionInfo) -> list[str]:
    return sorted(d.code for d in exc.value.diagnostics)


# --------------------------------------------------------------------------- the twin's recording


def twin_recording() -> dict:
    """The recording ``bdz-registry record`` writes for the fake's plain twin,
    from its answers in process (the provider needs no daemon for them)."""
    from buldoz_engine.plain import ProviderSchemas
    from buldoz_fake.plain import Provider
    from buldoz_fake.registry import FakeRegistry
    from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6
    from buldoz_registry.tfplugin import record

    p = Provider(FakeRegistry(FAKE))
    answers = [p.GetProviderSchema(tf6.GetProviderSchema.Request(), None),
               p.GetMetadata(tf6.GetMetadata.Request(), None),
               p.GetResourceIdentitySchemas(tf6.GetResourceIdentitySchemas.Request(), None),
               p.GetFunctions(tf6.GetFunctions.Request(), None)]
    schemas = ProviderSchemas(6, *(a.SerializeToString(deterministic=True) for a in answers))
    return record(schemas, provider="buldoz/fake", version=load_json(FAKE / "manifest.json")["version"],
                  licence="Apache-2.0")


def identity_draft(recording: dict, entries: dict[str, dict]) -> dict[str, dict]:
    """The ``generated:`` part of each twin type: what a generator gives when
    the Terraform names are the native names (the twin's case): the target
    from the twin's type map; every settable attribute that is a top-level
    property → that property; computed-only → ignore; every attribute that is
    a property → a ref to it; the import id as the plain path takes it (the
    primary identifier, or a JSON object of a composite one)."""
    out: dict[str, dict] = {}
    for tf_type, schema in sorted(recording["GetProviderSchema"]["resource_schemas"].items()):
        native = TWIN[tf_type]
        props = entries[native]["schema"]["properties"]
        attrs = schema["block"].get("attributes", [])
        primary = [p[0] for p in entries[native]["identity"]["primary"]]
        draft = {"target": {"type": native},
                 "attrs": {a["name"]: {"path": [a["name"]]} for a in attrs
                           if a["name"] in props and (a.get("optional") or a.get("required"))},
                 "ignore": sorted(a["name"] for a in attrs if a.get("computed") and not a.get("optional")),
                 "refs": {a["name"]: [a["name"]] for a in attrs if a["name"] in props},
                 "import": {"id": f"${primary[0]}" if len(primary) == 1 else {"json": primary},
                            "identifier": {p: f"${p}" for p in primary}}}
        out[tf_type] = {k: v for k, v in draft.items() if v}
    return out


def test_rg16_recording_is_the_twins_answers():
    assert load_json(RECORDING) == twin_recording()


def test_rg16_fake_tfmap_maps_every_recorded_attribute_of_every_twin_type():
    recording = load_json(RECORDING)["GetProviderSchema"]
    tfmap = load_json(FAKE / "tfmap.json")
    assert tfmap["provider"] == "buldoz/fake"
    assert sorted(tfmap["types"]) == sorted(recording["resource_schemas"]) == sorted(TWIN)
    assert sorted(tfmap["data_sources"]) == sorted(recording["data_source_schemas"])
    for tf_type, entry in tfmap["types"].items():
        names = {a["name"] for a in recording["resource_schemas"][tf_type]["block"].get("attributes", [])}
        covered = set(entry.get("attrs", {})) | set(entry.get("ignore", [])) | set(entry.get("drop", {})) \
            | set(entry.get("state_only", []))
        assert covered == names, tf_type
        assert set(entry["refs"]) == names, tf_type  # every attribute can be referenced
    identity = tfmap["data_sources"]["fake_caller_identity"]
    assert identity["target"] == {"backend": {"account": "account", "partition": "partition"}}


def test_rg16_generated_parts_are_the_identity_draft():
    draft = identity_draft(load_json(RECORDING), _fake_entries())
    source = load_tfmap("buldoz/fake", FAKE_TFMAP)
    generated = {f.name: f.doc.get("generated") for f in source.files if f.kind == "types"}
    assert generated == draft


def test_rg16_fake_bundle_rebuilt_with_its_tfmap(tmp_path):
    """The fixture's root (the tfmap generates no alias: the twin's names are
    the native ones), its tfmap.json byte for byte, and the manifest's hash."""
    layer = tmp_path / "curated"
    for type_name, entry in _fake_entries().items():
        (layer / f"{type_name.split(':')[1]}.json").parent.mkdir(parents=True, exist_ok=True)
        (layer / f"{type_name.split(':')[1]}.json").write_text(json.dumps(entry))
    (layer / "normalizers").mkdir()
    shutil.copy(FAKE / "normalizers" / "vectors.json", layer / "normalizers" / "vectors.json")
    out = tmp_path / "bundle"
    rc = registry_main(["build", "--ns", "fake", "--version", "2026.12.0", "--out", str(out),
                        "--tfmap", f"buldoz/fake={FAKE_TFMAP}", f"curated:{layer}", f"curated:{SPECS / 'fake-functions'}"])
    assert rc == 0
    manifest, fixture = load_json(out / "manifest.json"), load_json(FAKE / "manifest.json")
    assert manifest["root"] == fixture["root"]
    assert (out / "tfmap.json").read_bytes() == (FAKE / "tfmap.json").read_bytes()
    assert manifest["files"]["tfmap.json"] == fixture["files"]["tfmap.json"] == \
        digest_bytes((FAKE / "tfmap.json").read_bytes())
    bundle = Bundle.open(FAKE, expected_root=fixture["root"])
    assert bundle.side_file("tfmap.json") == load_json(FAKE / "tfmap.json")  # hash-checked by the loader


# --------------------------------------------------------------------------- RG-15 the build


TAGGED = {"target": {"type": "fake:Tagged"}, "attrs": {"name": {"path": ["Name"]}, "size": {"path": ["Size"]},
                                                       "name_prefix": {"autoname_prefix": True},
                                                       "tags": {"tags": True}},
          "ignore": ["id"], "refs": {"id": ["Id"]}, "import": {"identifier": {"Id": "$id"}}}


def test_rg15_tfmap_is_listed_in_files_and_outside_the_root(tmp_path):
    base = build([_fake_layer()], ns="fake", version="0", out_dir=tmp_path / "plain")
    one = _build(tmp_path, [("types", "fake_tagged", {"generated": {**TAGGED, "attrs": {"Size": {"path": ["Size"]}}}})],
                 out="one")
    two = _build(tmp_path, [("types", "fake_tagged", {"generated": {**TAGGED, "attrs": {"Mode": {"path": ["Mode"]}}}})],
                 out="two")
    assert base.root == one.root == two.root  # no rename: the entries are untouched
    for out, result in (("one", one), ("two", two)):
        manifest = load_json(tmp_path / out / "manifest.json")
        data = (tmp_path / out / "tfmap.json").read_bytes()
        assert manifest["files"]["tfmap.json"] == digest_bytes(data)
        assert json.loads(data) == result.tfmap
        assert Bundle.open(tmp_path / out).side_file("tfmap.json") == result.tfmap
    assert not (tmp_path / "plain" / "tfmap.json").exists()
    assert "tfmap.json" not in load_json(tmp_path / "plain" / "manifest.json")["files"]


def test_rg15_curated_part_wins_per_key_and_per_attribute(tmp_path):
    generated = {**TAGGED, "drop": {"force": "behaviour"}}
    curated = {"attrs": {"size": None, "mode": {"path": ["Mode"], "value": {"case": "upper"}}},
               "ignore": ["id", "arn"], "drop": None, "verified": {"fake": "2026.12.0"}}
    result = _build(tmp_path, [("types", "fake_tagged", {"generated": generated, "curated": curated})])
    entry = result.tfmap["types"]["fake_tagged"]
    assert entry["attrs"] == {"name": {"path": ["Name"]}, "name_prefix": {"autoname_prefix": True},
                              "tags": {"tags": True}, "mode": {"path": ["Mode"], "value": {"case": "upper"}}}
    assert entry["ignore"] == ["id", "arn"] and "drop" not in entry
    assert entry["origin"] == "curated" and entry["verified"] == {"fake": "2026.12.0"}
    assert merge_parts(generated, None)["origin"] == "generated"


def test_rg15_aliases_generated_from_renames(tmp_path):
    """Rule 10: name → /Name is spelled like the property's name: no alias;
    size_gb → /Size is a rename: an alias of /Size; tags and dotted paths
    give none."""
    docs = [("types", "fake_tagged", {"curated": {**TAGGED, "attrs": {
        **TAGGED["attrs"], "size_gb": {"path": ["Size"]}, "endpoint_url": {"path": ["Endpoint"]}}}})]
    result = _build(tmp_path, docs)
    props = result.entries["fake:Tagged"]["properties"]
    assert props["/Size"]["classic_aliases"] == ["size_gb"]
    assert props["/Endpoint"]["classic_aliases"] == ["endpoint_url"]
    assert "classic_aliases" not in props["/Name"] and "classic_aliases" not in props["/Tags"]
    assert result.provenance["entries"]["fake:Tagged"]["/properties/~1Size/classic_aliases"] == {
        "layer": "tfmap", "source": "fake_tagged.yaml"}
    plain = build([_fake_layer()], ns="fake", version="0")
    assert result.root != plain.root  # the aliases are in the entries: the root moves
    assert Bundle.open(tmp_path / "bundle").entry("fake:Tagged")["properties"]["/Size"]["classic_aliases"] == \
        ["size_gb"]


def test_rg15_hand_alias_contradicting_the_tfmap_fails(tmp_path):
    entries = _fake_entries()
    tagged = copy.deepcopy(entries["fake:Tagged"])
    tagged["properties"]["/Mode"]["classic_aliases"] = ["size_gb"]  # hand: size_gb means Mode
    layer = layer_from_docs("curated", [(tagged if t == "fake:Tagged" else e, f"{t}.json") for t, e in entries.items()],
                            vectors=load_json(FAKE / "normalizers" / "vectors.json")["normalizers"])
    docs = [("types", "fake_tagged", {"curated": {"target": {"type": "fake:Tagged"},
                                                  "attrs": {"size_gb": {"path": ["Size"]}}}})]
    with pytest.raises(BuildError) as exc:
        _build(tmp_path, docs, layers=[layer])
    assert _codes(exc) == ["registry.build.alias_conflict"]
    assert "/Mode" in str(exc.value) and "size_gb" in str(exc.value)
    # a hand alias the tfmap agrees with is kept, first
    tagged["properties"]["/Mode"]["classic_aliases"] = ["mode_name"]
    tagged["properties"].setdefault("/Size", {})["classic_aliases"] = ["capacity"]
    layer = layer_from_docs("curated", [(tagged if t == "fake:Tagged" else e, f"{t}.json") for t, e in entries.items()],
                            vectors=load_json(FAKE / "normalizers" / "vectors.json")["normalizers"])
    result = _build(tmp_path, docs + [("types", "fake_slow", {"curated": {"target": {"type": "fake:Slow"},
                                                                          "attrs": {"capacity": {"path": ["Capacity"]}}}})],
                    layers=[layer], out="ok")
    assert result.entries["fake:Tagged"]["properties"]["/Size"]["classic_aliases"] == ["capacity", "size_gb"]
    # two Terraform types renaming one attribute to two properties of one type
    docs2 = docs + [("types", "fake_tagged_copy", {"curated": {"target": {"type": "fake:Tagged"},
                                                               "attrs": {"size_gb": {"path": ["Mode"]}}}})]
    with pytest.raises(BuildError) as exc:
        _build(tmp_path, docs2, out="two")
    assert _codes(exc) == ["registry.build.alias_conflict"]


@pytest.mark.parametrize(("entry", "code"), [
    ({"target": {"type": "fake:Nope"}}, "registry.build.tfmap_unknown_type"),
    ({"target": {"type": "fake:Tagged"}, "attrs": {"x": {"path": ["Nope"]}}}, "registry.build.tfmap_unknown_path"),
    ({"target": {"type": "fake:Tagged"}, "refs": {"x": ["Tags", "*", "Nope"]}}, "registry.build.tfmap_unknown_path"),
    ({"target": {"type": "fake:Tagged"}, "refs": {"x": "$self.Nope"}}, "registry.build.tfmap_unknown_path"),
    ({"target": {"type": "fake:Tagged"}, "import": {"identifier": {"Nope": "$id"}}},
     "registry.build.tfmap_unknown_path"),
    ({"target": {"type": "fake:Parent"}, "attrs": {"name_prefix": {"autoname_prefix": True}}},
     "registry.build.tfmap_autoname"),
    ({"target": {"type": "fake:Tagged"}, "attrs": {"x": {"path": ["Size"]}}, "ignore": ["x"]},
     "registry.build.tfmap_invalid"),
    ({"target": {"type": "fake:Tagged"}, "attrs": {"x": {"path": ["Size"], "unit": {"tf": "s", "native": "GiB"}}}},
     "registry.build.tfmap_invalid"),
    ({"target": {"type": "fake:Member"}, "attrs": {"tags": {"tags": True}}}, "registry.build.tfmap_invalid"),
    ({"target": {"type": "fake:Tagged"}, "attrs": {"x": {"split": {"tf": "fake_missing", "args": {"a": "$item"}}}}},
     "registry.build.tfmap_invalid"),
    ({"target": {"type": "fake:Parent"}, "attrs": {"rule": {"split": {"type": "fake:Rule",
                                                                       "props": {"ParentId": "$self.Nope"}}}}},
     "registry.build.tfmap_unknown_path"),
    ({"target": {"type": "fake:Tagged", "extra": [{"suffix": "x", "type": "fake:Nope", "props": {"A": "b"}}]}},
     "registry.build.tfmap_unknown_type"),
    ({"target": {"property": ["Encryption"], "parent": "fake_missing", "parent_by": {"name": "Name"}}},
     "registry.build.tfmap_invalid"),
    ({"target": {"type": "fake:Tagged"}, "attrs": {"x": {"path": ["Size"], "codec": "gzip"}}},
     "registry.build.tfmap_invalid"),
])
def test_rg15_rules_are_checked(tmp_path, entry, code):
    with pytest.raises(BuildError) as exc:
        _build(tmp_path, [("types", "fake_x", {"curated": entry})])
    assert set(_codes(exc)) == {code}


def test_rg15_property_targets_split_and_extra_against_the_bundle(tmp_path):
    """A folded child (method checked against the parent's methods), a split
    into a native type, an extra node and a data source read by identifier."""
    composite = {"target": {"type": "fake:Composite"}, "attrs": {"name": {"path": ["Name"]}},
                 "refs": {"id": ["Name"]}, "import": {"identifier": {"Name": "$id"}}}
    parent = {"target": {"type": "fake:Parent", "extra": [{"suffix": "member", "type": "fake:Member", "when": "group",
                                                           "props": {"GroupId": "$group", "MemberName": "$self.Id"},
                                                           "import": {"identifier": {"GroupId": "$group",
                                                                                     "MemberName": "$id"}}}]},
              "attrs": {"name": {"path": ["Name"]},
                        "rule": {"split": {"type": "fake:Rule", "props": {"ParentId": "$self.Id"},
                                           "attrs": {"port": {"path": ["Port"], "codec": "number_string"},
                                                     "cidr": {"path": ["Cidr"]}},
                                           "exclusive": True}}}}
    docs = [("types", "fake_composite", {"curated": composite}),
            ("types", "fake_parent", {"curated": parent}),
            ("types", "fake_composite_encryption", {"curated": {
                "target": {"property": ["Encryption"], "parent": "fake_composite",
                           "parent_by": {"bucket": "id"}, "method": "set_encryption"},
                "attrs": {"algorithm": {"path": ["Algorithm"]}}}}),
            ("types", "fake_composite_cors_rule", {"curated": {
                "target": {"property": ["CorsRules"], "parent": "fake_composite", "parent_by": {"bucket": "id"},
                           "item": "$rule", "method": "add_cors_rule"}}}),
            ("data_sources", "fake_parent", {"curated": {"target": {"type": "fake:Parent", "by": {"Id": "$id"}},
                                                         "refs": {"name": ["Name"]}}})]
    result = _build(tmp_path, docs)
    assert sorted(result.tfmap["types"]) == ["fake_composite", "fake_composite_cors_rule",
                                             "fake_composite_encryption", "fake_parent"]
    assert result.tfmap["data_sources"]["fake_parent"]["target"]["type"] == "fake:Parent"
    wrong = copy.deepcopy(docs)
    wrong[2][2]["curated"]["target"]["method"] = "set_lifecycle"
    wrong[2][2]["curated"]["attrs"] = {"nope": {"path": ["Nope"]}}  # relative to /Encryption
    wrong[3][2]["curated"]["target"]["property"] = ["Encryption"]  # not a list: no item
    with pytest.raises(BuildError) as exc:
        _build(tmp_path, wrong, out="wrong")
    assert _codes(exc) == ["registry.build.tfmap_invalid", "registry.build.tfmap_method",
                           "registry.build.tfmap_method", "registry.build.tfmap_unknown_path"]


def test_rg15_skip_invalid_leaves_generated_only_entries_out(tmp_path):
    good = {"target": {"type": "fake:Tagged"}}
    bad = {"target": {"type": "fake:Nope"}}
    docs = [("types", "fake_tagged", {"generated": good}), ("types", "fake_nope", {"generated": bad}),
            ("data_sources", "fake_gone", {"generated": {"target": {"type": "fake:Nope", "by": {"Id": "$id"}}}})]
    result = _build(tmp_path, docs, skip_invalid=True)
    assert sorted(result.tfmap["types"]) == ["fake_tagged"] and "data_sources" not in result.tfmap
    assert sorted(k for k in result.skipped if k.startswith("tfmap:")) == ["tfmap:data.fake_gone", "tfmap:fake_nope"]
    with pytest.raises(BuildError):  # a curated entry still fails the build
        _build(tmp_path, [("types", "fake_nope", {"generated": bad, "curated": {"ignore": ["id"]}})],
               skip_invalid=True, out="curated")


def test_rg15_authoring_files_from_a_directory(tmp_path):
    directory = tmp_path / "terraform"
    (directory / "data").mkdir(parents=True)
    (directory / "fake_tagged.yaml").write_text(yaml.safe_dump({"generated": TAGGED}))
    (directory / "data" / "fake_caller_identity.yaml").write_text(yaml.safe_dump(
        {"curated": {"target": {"backend": {"account": "account"}}}}))
    (directory / "README.md").write_text("not an entry")
    (directory / "fake_broken.yaml").write_text(yaml.safe_dump({"target": {"type": "fake:Tagged"}}))
    with pytest.raises(BuildError) as exc:
        build([_fake_layer()], ns="fake", version="0", tfmap=load_tfmap("buldoz/fake", directory))
    assert _codes(exc) == ["registry.build.tfmap_invalid"] and "fake_broken.yaml" in str(exc.value)
    (directory / "fake_broken.yaml").unlink()
    result = build([_fake_layer()], ns="fake", version="0", tfmap=load_tfmap("buldoz/fake", directory))
    assert sorted(result.tfmap["types"]) == ["fake_tagged"]
    assert result.tfmap["data_sources"] == {"fake_caller_identity": {
        "target": {"backend": {"account": "account"}}, "origin": "curated"}}
    with pytest.raises(BuildError) as exc:  # a provider that is not namespace/type
        build([_fake_layer()], ns="fake", version="0", tfmap=load_tfmap("fake", directory))
    assert _codes(exc) == ["registry.build.tfmap_invalid"]


def test_rg15_provider_level_keys(tmp_path):
    """account_from (tf-import ◆6), authored in _provider.yaml: compiled at the
    map's top level; its format references $account exactly once (rule 11)."""
    directory = tmp_path / "terraform"
    directory.mkdir()
    (directory / "fake_tagged.yaml").write_text(yaml.safe_dump({"generated": TAGGED}))
    rule = {"attr": "Arn", "format": "arn:$partition:$service:$region:$account:$resource"}
    (directory / "_provider.yaml").write_text(yaml.safe_dump({"account_from": rule}))
    result = build([_fake_layer()], ns="fake", version="0", tfmap=load_tfmap("buldoz/fake", directory))
    assert result.tfmap["account_from"] == rule and sorted(result.tfmap["types"]) == ["fake_tagged"]
    excluding = {**rule, "exclude": ["fake_target"]}  # proposal (C5): types that are no answer
    result = build([_fake_layer()], ns="fake", version="0",
                   tfmap=tfmap_from_docs("buldoz/fake", [("types", "fake_tagged", {"generated": TAGGED})],
                                         {"account_from": excluding}))
    assert result.tfmap["account_from"] == excluding
    for bad in ({"account_from": {**rule, "format": "arn:$a:$b"}}, {"account_from": {"attr": "Arn"}},
                {"accounts": rule}, ["not", "a", "mapping"], {"account_from": {**rule, "exclude": "fake_target"}},
                {"account_from": {**rule, "exclude": ["not a type"]}}):
        with pytest.raises(BuildError) as exc:
            build([_fake_layer()], ns="fake", version="0",
                  tfmap=tfmap_from_docs("buldoz/fake", [("types", "fake_tagged", {"generated": TAGGED})], bad))
        assert _codes(exc) == ["registry.build.tfmap_invalid"], bad


def test_rg15_packaged_schema_is_the_spec():
    from importlib import resources

    packaged = resources.files("buldoz_registry").joinpath("schemas/tfmap.schema.json").read_bytes()
    assert packaged == (SPECS / "tfmap.schema.json").read_bytes()
