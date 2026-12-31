"""The core of `bdz import terraform` (docs/plan/tf-import.md, step I1):
Terraform state (format 4) + address map → adoptions, on the fake alone
(the native `fake` bundle and its tfmap; `tffake`, the plain twin's bundle
generated from its recording). States and maps are synthetic."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from buldoz_core.registry import Bundle, TfMap
from buldoz_engine.tfimport import (
    TfImportError,
    import_state,
    parse_state,
    parse_tf_address,
    read_state,
    slug_keys,
)

SPECS = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0"
FAKE = "provider[\"registry.opentofu.org/buldoz/fake\"]"


@pytest.fixture(scope="module")
def bundles(tmp_path_factory) -> dict[str, Any]:
    from buldoz_registry.build import build, tfplugin_layer

    out = tmp_path_factory.mktemp("tffake") / "bundle"
    build([tfplugin_layer(SPECS / "fake-plain" / "recording.json", ns="tffake")], ns="tffake",
          version="2026.12.0", out_dir=out)
    return {"tffake": Bundle.open(out), "fake": Bundle.open(SPECS / "fake-registry")}


def resource(type_: str, name: str, instances: list[dict[str, Any]], *, module: str | None = None,
             mode: str = "managed", provider: str = FAKE) -> dict[str, Any]:
    r: dict[str, Any] = {"mode": mode, "type": type_, "name": name, "provider": provider,
                         "instances": [{"schema_version": 0, "sensitive_attributes": [], **i} for i in instances]}
    if module:
        r["module"] = module
    return r


def state(*resources: dict[str, Any], outputs: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"version": 4, "terraform_version": "1.9.8", "serial": 12, "lineage": "00000000-aaaa",
            "outputs": outputs or {}, "resources": list(resources)}


def amap(*entries: dict[str, Any], tfmaps: dict[str, str] | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {"address_map_version": 1, "source": {"root": "..", "sources_hash": "sha256:" + "0" * 64},
                           "stack": "demo", "entries": sorted(entries, key=lambda e: e["tf"])}
    if tfmaps is not None:
        doc["tfmaps"] = tfmaps
    return doc


def node(address: str, type_: str, backend: str = "tffake.default", **extra: Any) -> dict[str, Any]:
    return {"address": address, "type": type_, "backend": backend, **extra}


def run(st: dict[str, Any], mp: dict[str, Any], bundles: dict[str, Any]):
    return import_state(parse_state(st), mp, bundles)


# --------------------------------------------------------------------------- addresses

@pytest.mark.parametrize("text", [
    "fake_tagged.sized",
    "fake_tagged.sized[0]",
    'fake_named.policy["arn:aws:iam::aws:policy/ReadOnly"]',
    'module.labels["blue"].data.fake_caller_identity.me',
    "module.writers.module.badge.fake_single.this",
    "fake_tagged.replica[<i>]",
    "module.labels[<k>].fake_single.this",
    'module.a["x"]',
])
def test_tf_addresses_round_trip(text):
    assert str(parse_tf_address(text)) == text


@pytest.mark.parametrize("text", ["fake_tagged", "module.a.b", "fake_tagged.x[", "data.fake_x[0].y", "module."])
def test_tf_address_refused(text):
    with pytest.raises(ValueError):
        parse_tf_address(text)


def test_slug_keys_follow_the_converter():
    slugs = slug_keys(["plain-key", "arn:aws:iam::aws:policy/ReadOnly", "a/b", "a:b"])
    assert slugs["plain-key"] == "plain-key"
    assert slugs["arn:aws:iam::aws:policy/ReadOnly"] == "arn-aws-iam--aws-policy-ReadOnly"
    assert slugs["a/b"] == "a-b-" + hashlib.sha256(b"a/b").hexdigest()[:8]
    assert slugs["a:b"] == "a-b-" + hashlib.sha256(b"a:b").hexdigest()[:8]


# --------------------------------------------------------------------------- the state

def test_state_errors(tmp_path):
    with pytest.raises(TfImportError) as e:
        parse_state({"version": 3, "modules": []})
    assert e.value.code == "import.state_version"
    with pytest.raises(TfImportError) as e:
        parse_state({"encrypted_data": "…", "encryption_version": "v0", "meta": {}})
    assert e.value.code == "import.state_encrypted"
    with pytest.raises(TfImportError) as e:
        parse_state(state(resource("fake_tagged", "x", [{"attributes_flat": {"Id": "t"}}])))
    assert e.value.code == "import.state_invalid" and "refresh-only" in str(e.value)
    bad = tmp_path / "terraform.tfstate"
    bad.write_text("{not json")
    with pytest.raises(TfImportError) as e:
        read_state(bad)
    assert e.value.code == "import.state_invalid"


def test_state_read_from_a_file(tmp_path):
    path = tmp_path / "terraform.tfstate"
    path.write_text(json.dumps(state(
        resource("fake_tagged", "sized", [{"index_key": "small", "attributes": {"Id": "t-1"},
                                           "sensitive_attributes": [[{"type": "get_attr", "value": "Secret"}],
                                                                    [{"type": "get_attr", "value": "Rules"},
                                                                     {"type": "index",
                                                                      "value": {"value": 0, "type": "number"}},
                                                                     {"type": "get_attr", "value": "Key"}]]}],
                 module='module.a["x"]'),
        outputs={"pw": {"value": "…", "type": "string", "sensitive": True}, "id": {"value": "x", "type": "string"}})))
    st = read_state(path)
    assert (st.serial, st.lineage, st.terraform_version) == (12, "00000000-aaaa", "1.9.8")
    [inst] = st.instances
    assert inst.tf == 'module.a["x"].fake_tagged.sized["small"]'
    assert inst.sensitive == ("Rules[0].Key", "Secret")
    assert st.sensitive_outputs == ("pw",)


# --------------------------------------------------------------------------- the plain path

PLAIN_MAP = amap(
    {"tf": "data.fake_caller_identity.current", "skip": "data source"},
    {"tf": 'fake_member.lead["ann"]', "nodes": [node("lead:ann", "tffake:fake_member")]},
    {"tf": "fake_parent.org", "nodes": [node("org", "tffake:fake_parent", "tffake.ops")]},
    {"tf": "fake_tagged.replica[<i>]", "nodes": [node("replica:<i>", "tffake:fake_tagged")]},
    {"tf": "fake_tagged.sized[<k>]", "nodes": [node("sized:<k>", "tffake:fake_tagged")]},
    {"tf": "fake_named.policy[<k>]", "key": "slug", "nodes": [node("policy:<k>", "tffake:fake_named")]},
    {"tf": "module.labels[<k>].fake_single.this", "nodes": [node("labels:<k>/this", "tffake:fake_single")]},
    {"tf": "module.labels[<k>].data.fake_caller_identity.me", "skip": "data source"},
    {"tf": "module.writers.fake_member.member[<i>]", "nodes": [node("writers/member:<i>", "tffake:fake_member",
                                                                     "tffake.ops")]},
    {"tf": "fake_single.audit[0]", "nodes": [node("audit", "tffake:fake_single")]},
)


def plain_state() -> dict[str, Any]:
    ops = FAKE + ".ops"
    return state(
        resource("fake_caller_identity", "current", [{"attributes": {"account": "000000000001"}}], mode="data"),
        resource("fake_member", "lead", [{"index_key": "ann", "attributes": {"GroupId": "g-1", "MemberName": "ann"}}]),
        resource("fake_parent", "org", [{"attributes": {"Id": "p-1", "Name": "shop-org"}}], provider=ops),
        resource("fake_tagged", "replica", [{"index_key": 0, "attributes": {"Id": "t-r0"}},
                                            {"index_key": 1, "attributes": {"Id": "t-r1"}}]),
        resource("fake_tagged", "sized", [{"index_key": "small", "attributes": {"Id": "t-s"}},
                                          {"index_key": "large", "attributes": {"Id": "t-l"}}]),
        resource("fake_named", "policy", [{"index_key": "arn:aws:iam::aws:policy/ReadOnly",
                                           "attributes": {"Name": "arn:aws:iam::aws:policy/ReadOnly"}},
                                          {"index_key": "plain-key", "attributes": {"Name": "plain-key"}}]),
        resource("fake_single", "this", [{"attributes": {"Name": "blue"}}], module='module.labels["blue"]'),
        resource("fake_caller_identity", "me", [{"attributes": {"account": "000000000001"}}],
                 module='module.labels["blue"]', mode="data"),
        resource("fake_member", "member", [{"index_key": 0, "attributes": {"GroupId": "g-2", "MemberName": "bob"}}],
                 module="module.writers", provider=ops),
        resource("fake_single", "audit", [{"index_key": 0, "attributes": {"Name": "shop-audit"}}]),
        resource("fake_opaque", "image", [{"attributes": {"Id": "o-1"}}]),  # no entry
    )


def test_plain_path_adopts_every_instance_by_its_identity(bundles):
    result = run(plain_state(), PLAIN_MAP, bundles)
    got = {a: (x.identifier, x.backend, x.tf) for a, x in result.adoptions.items()}
    assert got == {
        "lead:ann": ({"GroupId": "g-1", "MemberName": "ann"}, "tffake.default", 'fake_member.lead["ann"]'),
        "org": ({"Id": "p-1"}, "tffake.ops", "fake_parent.org"),
        "replica:0": ({"Id": "t-r0"}, "tffake.default", "fake_tagged.replica[0]"),
        "replica:1": ({"Id": "t-r1"}, "tffake.default", "fake_tagged.replica[1]"),
        "sized:small": ({"Id": "t-s"}, "tffake.default", 'fake_tagged.sized["small"]'),
        "sized:large": ({"Id": "t-l"}, "tffake.default", 'fake_tagged.sized["large"]'),
        "policy:arn-aws-iam--aws-policy-ReadOnly": ({"Name": "arn:aws:iam::aws:policy/ReadOnly"}, "tffake.default",
                                                     'fake_named.policy["arn:aws:iam::aws:policy/ReadOnly"]'),
        "policy:plain-key": ({"Name": "plain-key"}, "tffake.default", 'fake_named.policy["plain-key"]'),
        "labels:blue/this": ({"Name": "blue"}, "tffake.default", 'module.labels["blue"].fake_single.this'),
        "writers/member:0": ({"GroupId": "g-2", "MemberName": "bob"}, "tffake.ops",
                             "module.writers.fake_member.member[0]"),
        "audit": ({"Name": "shop-audit"}, "tffake.default", "fake_single.audit[0]"),
    }
    assert {x.source for x in result.adoptions.values()} == {"plain identity"}
    assert [(f.kind, f.tf) for f in result.needs_human] == [("not_covered", "fake_opaque.image")]
    assert result.skipped == [
        {"tf": "data.fake_caller_identity.current", "reason": "data source"},
        {"tf": 'module.labels["blue"].data.fake_caller_identity.me', "reason": "data source"},
    ]
    assert result.backends_by_provider == {FAKE: ["tffake.default"], FAKE + ".ops": ["tffake.ops"]}
    report = result.report()
    assert report["summary"] == {"instances": 12, "adopted": 11, "nodes": 11, "folded": 0, "skipped": 2,
                                 "needs_human": 1, "secrets": 0}
    assert list(report["adoptions"]) == sorted(report["adoptions"])
    json.dumps(report)  # JSON-ready


def test_slugged_keys_collide_among_the_states_keys(bundles):
    mp = amap({"tf": "fake_named.policy[<k>]", "key": "slug", "nodes": [node("policy:<k>", "tffake:fake_named")]})
    st = state(resource("fake_named", "policy", [{"index_key": k, "attributes": {"Name": k}}
                                                 for k in ("a/b", "a:b", "ok")]))
    result = run(st, mp, bundles)
    assert sorted(result.adoptions) == sorted(["policy:ok", "policy:a-b-" + hashlib.sha256(b"a/b").hexdigest()[:8],
                                               "policy:a-b-" + hashlib.sha256(b"a:b").hexdigest()[:8]])


def test_a_verbatim_key_outside_the_charset_needs_a_human(bundles):
    mp = amap({"tf": "fake_named.policy[<k>]", "nodes": [node("policy:<k>", "tffake:fake_named")]})
    st = state(resource("fake_named", "policy", [{"index_key": "a/b", "attributes": {"Name": "a/b"}}]))
    result = run(st, mp, bundles)
    assert not result.adoptions
    assert [f.kind for f in result.needs_human] == ["invalid_address"]


def test_a_count_pattern_does_not_match_a_for_each_key(bundles):
    mp = amap({"tf": "fake_tagged.replica[<i>]", "nodes": [node("replica:<i>", "tffake:fake_tagged")]})
    st = state(resource("fake_tagged", "replica", [{"index_key": "zero", "attributes": {"Id": "t"}}]))
    assert [f.kind for f in run(st, mp, bundles).needs_human] == ["not_covered"]


def test_an_explicit_entry_wins_over_a_pattern(bundles):
    mp = amap({"tf": "fake_tagged.sized[<k>]", "nodes": [node("sized:<k>", "tffake:fake_tagged")]},
              {"tf": 'fake_tagged.sized["small"]', "nodes": [node("small", "tffake:fake_tagged")]})
    st = state(resource("fake_tagged", "sized", [{"index_key": "small", "attributes": {"Id": "t-s"}},
                                                 {"index_key": "big", "attributes": {"Id": "t-b"}}]))
    assert sorted(run(st, mp, bundles).adoptions) == ["sized:big", "small"]


def test_a_missing_identity_attribute_needs_a_human(bundles):
    mp = amap({"tf": "fake_tagged.x", "nodes": [node("x", "tffake:fake_tagged")]})
    st = state(resource("fake_tagged", "x", [{"attributes": {"Id": None, "Name": "x"}}]))
    [finding] = run(st, mp, bundles).needs_human
    assert finding.kind == "missing_identity" and "Id" in finding.message


def test_unknown_namespace_and_type(bundles):
    mp = amap({"tf": "fake_tagged.x", "nodes": [node("x", "tfother:fake_tagged", "tfother.default")]},
              {"tf": "fake_tagged.y", "nodes": [node("y", "tffake:fake_nothing")]})
    st = state(resource("fake_tagged", "x", [{"attributes": {"Id": "t"}}]),
               resource("fake_tagged", "y", [{"attributes": {"Id": "t"}}]))
    assert sorted(f.kind for f in run(st, mp, bundles).needs_human) == ["no_bundle", "unknown_type"]


# --------------------------------------------------------------------------- moved, skip

def test_moved_addresses_are_followed(bundles):
    mp = amap({"tf": "fake_parent.legacy", "moved_to": "fake_parent.org"},
              {"tf": "fake_parent.org", "nodes": [node("org", "tffake:fake_parent")]},
              {"tf": "module.old", "moved_to": "module.team"},
              {"tf": "module.team.fake_parent.group", "nodes": [node("team/group", "tffake:fake_parent")]},
              {"tf": "fake_tagged.one", "moved_to": "fake_tagged.many[0]"},
              {"tf": "fake_tagged.many[<i>]", "nodes": [node("many:<i>", "tffake:fake_tagged")]})
    st = state(resource("fake_parent", "legacy", [{"attributes": {"Id": "p-1"}}]),
               resource("fake_parent", "group", [{"attributes": {"Id": "p-2"}}], module="module.old"),
               resource("fake_tagged", "one", [{"attributes": {"Id": "t-0"}}]),
               resource("fake_tagged", "many", [{"index_key": 1, "attributes": {"Id": "t-1"}}]))
    result = run(st, mp, bundles)
    assert {a: x.tf for a, x in result.adoptions.items()} == {
        "org": "fake_parent.legacy", "team/group": "module.old.fake_parent.group",
        "many:0": "fake_tagged.one", "many:1": "fake_tagged.many[1]"}
    assert not result.needs_human


def test_a_move_whose_target_is_also_in_the_state_needs_a_human(bundles):
    mp = amap({"tf": "fake_parent.legacy", "moved_to": "fake_parent.org"},
              {"tf": "fake_parent.org", "nodes": [node("org", "tffake:fake_parent")]})
    st = state(resource("fake_parent", "legacy", [{"attributes": {"Id": "p-1"}}]),
               resource("fake_parent", "org", [{"attributes": {"Id": "p-2"}}]))
    result = run(st, mp, bundles)
    assert result.adoptions["org"].identifier == {"Id": "p-2"}
    assert [(f.kind, f.tf) for f in result.needs_human] == [("moved_conflict", "fake_parent.legacy")]


def test_skips(bundles):
    mp = amap({"tf": "fake_tagged.scratch", "skip": "removed block"},
              {"tf": "module.gone", "skip": "removed block"},
              {"tf": "data.fake_lookup.image[<i>]", "skip": "data source"})
    st = state(resource("fake_tagged", "scratch", [{"attributes": {"Id": "t"}}]),
               resource("fake_tagged", "x", [{"attributes": {"Id": "t"}}], module='module.gone["a"].module.inner'),
               resource("fake_lookup", "image", [{"index_key": 0, "attributes": {}}], mode="data"),
               resource("fake_lookup", "other", [{"attributes": {}}], mode="data"))  # no entry: a data source
    result = run(st, mp, bundles)
    assert not result.adoptions and not result.needs_human
    assert result.skipped == [
        {"tf": "data.fake_lookup.image[0]", "reason": "data source"},
        {"tf": "data.fake_lookup.other", "reason": "data source"},
        {"tf": "fake_tagged.scratch", "reason": "removed block"},
        {"tf": 'module.gone["a"].module.inner.fake_tagged.x', "reason": "removed block"},
    ]


# --------------------------------------------------------------------------- native types (tfmap)

def test_native_identity_through_the_fake_tfmap(bundles):
    mp = amap({"tf": "fake_tagged.x", "nodes": [node("x", "fake:Tagged", "fake.default")]},
              {"tf": "fake_member.m", "nodes": [node("m", "fake:Member", "fake.default")]},
              tfmaps={"fake": bundles["fake"].manifest["files"]["tfmap.json"]})
    st = state(resource("fake_tagged", "x", [{"attributes": {"Id": "t-1", "Name": "x"}}]),
               # the state lacks MemberName: parsed from the plain path's JSON import id
               resource("fake_member", "m", [{"attributes": {"GroupId": "g-1", "MemberName": None,
                                                             "id": json.dumps({"GroupId": "g-1",
                                                                               "MemberName": "ann"})}}]))
    result = run(st, mp, bundles)
    assert result.adoptions["x"].identifier == {"Id": "t-1"}
    assert result.adoptions["x"].source == "tfmap import"
    assert result.adoptions["m"].identifier == {"GroupId": "g-1", "MemberName": "ann"}
    assert result.adoptions["m"].source == "tfmap import, id parsed"
    assert not result.warnings


def test_a_tfmap_other_than_the_conversions_warns(bundles):
    mp = amap(tfmaps={"fake": "sha256:" + "1" * 64, "tfother": "sha256:" + "2" * 64})
    result = run(state(), mp, bundles)
    assert len(result.warnings) == 2 and "absent" in result.warnings[1]


class StubBundle:
    """A bundle with a hand-written tfmap: the rules the fake's identity map
    does not exercise (id templates, extra nodes, splits)."""

    def __init__(self, types: dict[str, Any], tfmap_types: dict[str, Any]):
        self._types = types
        self._tfmap = TfMap("example/x", 1, tfmap_types, {})
        self.manifest = {"files": {"tfmap.json": "sha256:" + "3" * 64}}

    def __contains__(self, type_ref: str) -> bool:
        return type_ref in self._types

    def entry(self, type_ref: str) -> dict[str, Any]:
        return self._types[type_ref]

    def tfmap(self) -> TfMap:
        return self._tfmap


STUB = StubBundle(
    {"ex:Policy": {"identity": {"primary": [["RoleName"], ["PolicyName"]]}},
     "ex:Gateway": {"identity": {"primary": [["GatewayId"]]}},
     "ex:Attachment": {"identity": {"primary": [["GatewayId"], ["VpcId"]]}},
     "ex:Rule": {"identity": {"primary": [["RuleId"]]}},
     "ex:Group": {"identity": {"primary": [["GroupId"]]}}},
    {"x_role_policy": {"target": {"type": "ex:Policy"}, "origin": "curated",
                       "import": {"id": "$role:$name", "identifier": {"RoleName": "$role", "PolicyName": "$tf.name"}}},
     "x_gateway": {"target": {"type": "ex:Gateway",
                              "extra": [{"suffix": "attachment", "type": "ex:Attachment", "when": "vpc_id",
                                         "import": {"identifier": {"GatewayId": "$id", "VpcId": "$vpc_id"}}}]},
                   "origin": "curated", "import": {"identifier": {"GatewayId": "$id"}}},
     "x_group": {"target": {"type": "ex:Group"}, "origin": "curated"}})


def test_tfmap_rules_ids_extra_nodes_and_gaps():
    mp = amap({"tf": "x_role_policy.p", "nodes": [node("p", "ex:Policy", "ex.default")]},
              {"tf": "x_gateway.g", "nodes": [node("g", "ex:Gateway", "ex.default"),
                                              node("g-attachment", "ex:Attachment", "ex.default",
                                                   part="extra:attachment")]},
              {"tf": "x_group.s", "nodes": [node("s", "ex:Group", "ex.default"),
                                            node("s-rule", "ex:Rule", "ex.default", part="split:ingress")]},
              {"tf": "x_unmapped.u", "nodes": [node("u", "ex:Group", "ex.default")]})
    st = state(resource("x_role_policy", "p", [{"attributes": {"id": "worker:inline", "policy": "{}"}}]),
               resource("x_gateway", "g", [{"attributes": {"id": "igw-1", "vpc_id": "vpc-1"}}]),
               resource("x_group", "s", [{"attributes": {"id": "sg-1"}}]),
               resource("x_unmapped", "u", [{"attributes": {"id": "u-1"}}]))
    result = run(st, mp, {"ex": STUB})
    assert result.adoptions["p"].identifier == {"RoleName": "worker", "PolicyName": "inline"}
    assert result.adoptions["p"].source == "tfmap import, id parsed"
    assert result.adoptions["g"].identifier == {"GatewayId": "igw-1"}
    assert result.adoptions["g-attachment"].identifier == {"GatewayId": "igw-1", "VpcId": "vpc-1"}
    assert sorted((f.kind, f.address) for f in result.needs_human) == [
        ("no_import_rule", "s"), ("no_import_rule", "u"), ("split_node", "s-rule")]


def test_an_id_that_does_not_parse_needs_a_human():
    mp = amap({"tf": "x_role_policy.p", "nodes": [node("p", "ex:Policy", "ex.default")]})
    st = state(resource("x_role_policy", "p", [{"attributes": {"id": "no-separator"}}]))
    [finding] = run(st, mp, {"ex": STUB}).needs_human
    assert finding.kind == "missing_identity"


# --------------------------------------------------------------------------- folded resources

def test_folded_items_are_checked_against_their_parent(bundles):
    mp = amap({"tf": "fake_parent.org", "nodes": [node("org", "tffake:fake_parent")]},
              {"tf": "fake_member.att[<k>]", "key": "slug",
               "property_of": {"address": "org", "path": ["Members"], "item": "$MemberName"}},
              {"tf": "fake_member.orphan", "property_of": {"address": "nobody", "path": ["Members"]}})
    st = state(resource("fake_parent", "org", [{"attributes": {"Id": "p-1"}}]),
               resource("fake_member", "att", [{"index_key": "a", "attributes": {"GroupId": "p-1",
                                                                                 "MemberName": "ann"}}]),
               resource("fake_member", "orphan", [{"attributes": {"GroupId": "p-1", "MemberName": "bob"}}]))
    result = run(st, mp, bundles)
    assert sorted(result.adoptions) == ["org"]
    assert result.folded == [{"tf": 'fake_member.att["a"]', "parent": "org", "path": ["Members"], "item": "ann"}]
    assert [(f.kind, f.address) for f in result.needs_human] == [("parent_not_adopted", "nobody")]


# --------------------------------------------------------------------------- secrets, tainted, deposed

def test_secrets_are_listed_never_valued_and_never_identifiers(bundles):
    mp = amap({"tf": "fake_secretive.s", "nodes": [node("s", "tffake:fake_secretive")]},
              {"tf": "fake_tagged.leaky", "nodes": [node("leaky", "tffake:fake_tagged")]})
    st = state(resource("fake_secretive", "s", [{"attributes": {"Id": "x-1", "Password": "hunter2"},
                                                 "sensitive_attributes": [[{"type": "get_attr",
                                                                            "value": "Password"}]]}]),
               resource("fake_tagged", "leaky", [{"attributes": {"Id": "hunter3"},
                                                  "sensitive_attributes": [[{"type": "get_attr", "value": "Id"}]]}]),
               outputs={"db_password": {"value": "hunter4", "type": "string", "sensitive": True}})
    result = run(st, mp, bundles)
    assert result.adoptions["s"].identifier == {"Id": "x-1"}
    assert [(f.kind, f.address) for f in result.needs_human] == [("sensitive_identifier", "leaky")]
    assert result.secrets == [{"tf": "fake_secretive.s", "paths": ["Password"]},
                              {"tf": "fake_tagged.leaky", "paths": ["Id"]},
                              {"output": "db_password"}]
    text = json.dumps(result.report())
    assert "hunter" not in text


def test_tainted_and_deposed_objects_are_not_adopted(bundles):
    mp = amap({"tf": "fake_tagged.t", "nodes": [node("t", "tffake:fake_tagged")]},
              {"tf": "fake_tagged.d", "nodes": [node("d", "tffake:fake_tagged")]})
    st = state(resource("fake_tagged", "t", [{"attributes": {"Id": "t-1"}, "status": "tainted"}]),
               resource("fake_tagged", "d", [{"attributes": {"Id": "d-new"}},
                                             {"attributes": {"Id": "d-old"}, "deposed": "00aa11bb"}]))
    result = run(st, mp, bundles)
    assert {a: x.identifier for a, x in result.adoptions.items()} == {"d": {"Id": "d-new"}}
    assert sorted(f.kind for f in result.needs_human) == ["deposed", "tainted"]


# --------------------------------------------------------------------------- the map itself

@pytest.mark.parametrize("mutate,message", [
    (lambda m: m["entries"].append(copy.deepcopy(m["entries"][0])), "two entries"),
    (lambda m: m["entries"].append({"tf": "fake_tagged.p[<k>]", "nodes": [node("p", "tffake:fake_tagged")]}),
     "placeholders"),
    (lambda m: m["entries"].extend([{"tf": "fake_tagged.a", "moved_to": "fake_tagged.b"},
                                    {"tf": "fake_tagged.b", "moved_to": "fake_tagged.a"}]), "cycle"),
    (lambda m: m["entries"].append({"tf": "fake_tagged.a", "moved_to": "module.b"}), "same kind"),
    (lambda m: m.pop("stack"), "stack"),
])
def test_invalid_maps(bundles, mutate, message):
    mp = amap({"tf": "fake_tagged.x", "nodes": [node("x", "tffake:fake_tagged")]})
    mutate(mp)
    with pytest.raises(TfImportError) as e:
        run(state(), mp, bundles)
    assert e.value.code == "import.map_invalid" and message in str(e.value)


def test_two_patterns_matching_one_instance(bundles):
    mp = amap({"tf": "module.m[<k>].fake_tagged.x[<i>]", "nodes": [node("m:<k>/x:<i>", "tffake:fake_tagged")]},
              {"tf": 'module.m[<k>].fake_tagged.x[<i>]'.replace("<k>", "<k2>"),
               "nodes": [node("n:<k2>/x:<i>", "tffake:fake_tagged")]})
    st = state(resource("fake_tagged", "x", [{"index_key": 0, "attributes": {"Id": "t"}}], module='module.m["a"]'))
    with pytest.raises(TfImportError) as e:
        run(st, mp, bundles)
    assert "several patterns" in str(e.value)


def test_two_instances_on_one_address(bundles):
    mp = amap({"tf": "fake_tagged.a", "nodes": [node("same", "tffake:fake_tagged")]},
              {"tf": "fake_tagged.b", "nodes": [node("same", "tffake:fake_tagged")]})
    st = state(resource("fake_tagged", "a", [{"attributes": {"Id": "t-a"}}]),
               resource("fake_tagged", "b", [{"attributes": {"Id": "t-b"}}]))
    result = run(st, mp, bundles)
    assert result.adoptions["same"].tf == "fake_tagged.a"
    assert [f.kind for f in result.needs_human] == ["duplicate_address"]


# --------------------------------------------------------------------------- accounts

def test_accounts_from_caller_identity_then_arns(bundles):
    from buldoz_engine.tfimport import accounts, parse_account, provider_source

    assert provider_source('module.x.provider["registry.terraform.io/hashicorp/aws"].ops') == "hashicorp/aws"
    rule = bundles["fake"].tfmap().account_from
    assert parse_account(rule, "arn:fake:fake:eu-west-3:000000000002:tagged/t-1") == "000000000002"
    assert parse_account(rule, "arn:aws:s3:::bucket") is None  # no account in a bucket's ARN
    assert parse_account(rule, "not an arn") is None
    ops = FAKE + ".ops"
    mp = amap({"tf": "fake_tagged.a", "nodes": [node("a", "fake:Tagged", "fake.default")]},
              {"tf": "fake_tagged.b", "nodes": [node("b", "fake:Tagged", "fake.ops")]},
              {"tf": "fake_tagged.c", "nodes": [node("c", "fake:Tagged", "fake.third")]},
              {"tf": "data.fake_caller_identity.me", "skip": "data source"})
    mp["accounts"] = {"fake.default": "default_account", "fake.ops": "ops_account", "fake.third": "third_account",
                      "fake.none": "none_account"}
    arn = "arn:fake:fake:eu-west-3:{}:tagged/t"
    st = state(resource("fake_caller_identity", "me", [{"attributes": {"account": "000000000001"}}], mode="data"),
               resource("fake_tagged", "a", [{"attributes": {"Id": "t-a", "Arn": arn.format("000000000009")}}]),
               resource("fake_tagged", "b", [{"attributes": {"Id": "t-b", "Arn": arn.format("000000000002")}}],
                        provider=ops),
               resource("fake_tagged", "c", [{"attributes": {"Id": "t-c", "Arn": arn.format("000000000003")}}],
                        provider=FAKE + ".third"),
               resource("fake_tagged", "c2", [{"attributes": {"Id": "t-d", "Arn": arn.format("000000000004")}}],
                        provider=FAKE + ".third"))
    mp["entries"].append({"tf": "fake_tagged.c2", "nodes": [node("c2", "fake:Tagged", "fake.third")]})
    result = run(st, mp, bundles)
    got = {a.key: a for a in accounts(result, mp, {"buldoz/fake": bundles["fake"].tfmap()})}
    # the data source wins over the resources' ARNs
    assert (got["default_account"].account, got["default_account"].sources) == \
        ("000000000001", ("data.fake_caller_identity.me",))
    assert (got["ops_account"].account, got["ops_account"].sources) == ("000000000002", ("fake_tagged.b",))
    assert got["third_account"].account is None and "2 different accounts" in got["third_account"].problem
    assert "000000000003" not in got["third_account"].problem
    assert got["none_account"].account is None and "no resource" in got["none_account"].problem


def test_accounts_shared_key_must_agree(bundles):
    from buldoz_engine.tfimport import accounts

    mp = amap({"tf": "fake_tagged.a", "nodes": [node("a", "fake:Tagged", "fake.default")]},
              {"tf": "fake_tagged.b", "nodes": [node("b", "fake:Tagged", "fake.use1")]})
    mp["accounts"] = {"fake.default": "default_account", "fake.use1": "default_account"}
    arn = "arn:fake:fake:{}:000000000005:tagged/t"
    st = state(resource("fake_tagged", "a", [{"attributes": {"Id": "t-a", "Arn": arn.format("eu-west-3")}}]),
               resource("fake_tagged", "b", [{"attributes": {"Id": "t-b", "Arn": arn.format("us-east-1")}}],
                        provider=FAKE + ".use1"))
    [answer] = accounts(run(st, mp, bundles), mp, {"buldoz/fake": bundles["fake"].tfmap()})
    assert answer.account == "000000000005" and answer.backends == ("fake.default", "fake.use1")


def test_accounts_rule_excludes_types(bundles):
    """account_from.exclude (proposal, C5): a type whose attr names another
    account's object (an event target's target, a subscription to another
    account's topic) is no answer; the provider's other resources still are."""
    from types import SimpleNamespace

    from buldoz_engine.tfimport import accounts

    fake = bundles["fake"].tfmap()
    rule = {**fake.account_from, "exclude": ["fake_target"]}
    tfmap = SimpleNamespace(data_sources=fake.data_sources, account_from=rule)
    mp = amap({"tf": "fake_tagged.a", "nodes": [node("a", "fake:Tagged", "fake.default")]},
              {"tf": "fake_tagged.b", "nodes": [node("b", "fake:Tagged", "fake.ops")]})
    mp["accounts"] = {"fake.default": "default_account", "fake.ops": "ops_account"}
    arn = "arn:fake:fake:eu-west-3:{}:tagged/t"
    st = state(resource("fake_tagged", "a", [{"attributes": {"Id": "t-a", "Arn": arn.format("000000000001")}}]),
               resource("fake_target", "x", [{"attributes": {"Arn": arn.format("000000000007")}}]),
               resource("fake_tagged", "b", [{"attributes": {"Id": "t-b", "Arn": arn.format("000000000002")}}],
                        provider=FAKE + ".ops"),
               resource("fake_target", "y", [{"attributes": {"Arn": arn.format("000000000007")}}],
                        provider=FAKE + ".ops"))
    got = {a.key: a for a in accounts(run(st, mp, bundles), mp, {"buldoz/fake": tfmap})}
    assert (got["default_account"].account, got["default_account"].sources) == ("000000000001", ("fake_tagged.a",))
    assert (got["ops_account"].account, got["ops_account"].sources) == ("000000000002", ("fake_tagged.b",))
    # without the exclusion the targets' ARNs disagree with the resources'
    tfmap.account_from = fake.account_from
    got = {a.key: a for a in accounts(run(st, mp, bundles), mp, {"buldoz/fake": tfmap})}
    assert got["default_account"].account is None and "2 different accounts" in got["default_account"].problem


# --------------------------------------------------------------------------- where the state is

def test_state_sources(tmp_path):
    from buldoz_engine.tfimport import state_source

    mp = amap()
    with pytest.raises(TfImportError):
        state_source(None, mp, tmp_path)
    mp["state"] = {"backend": "s3", "bucket": "example-state", "key": "app/prod", "region": "eu-west-1"}
    src = state_source(None, mp, tmp_path)
    assert (src.bucket, src.key, src.region, src.shown) == ("example-state", "app/prod", "eu-west-1",
                                                            "s3://example-state/app/prod?region=eu-west-1")
    assert state_source(None, mp, tmp_path, workspace="blue").key == "env:/blue/app/prod"
    mp["state"]["workspace_key_prefix"] = "ws"
    assert state_source(None, mp, tmp_path, workspace="blue").key == "ws/blue/app/prod"
    mp["state"] = {"backend": "local"}
    mp["source"]["root"] = "tf"
    assert state_source(None, mp, tmp_path).path == (tmp_path / "tf" / "terraform.tfstate").resolve()
    assert state_source(None, mp, tmp_path, workspace="blue").path == \
        (tmp_path / "tf" / "terraform.tfstate.d" / "blue" / "terraform.tfstate").resolve()
    src = state_source("s3://b/env:/x/k?region=eu-west-3&endpoint=http://127.0.0.1:9000", mp, tmp_path)
    assert (src.bucket, src.key, src.region, src.endpoint) == ("b", "env:/x/k", "eu-west-3", "http://127.0.0.1:9000")
    assert state_source("state.json", mp, tmp_path, cwd=tmp_path).path == tmp_path / "state.json"
    with pytest.raises(TfImportError):
        state_source("state.json", mp, tmp_path, workspace="blue")


class StubS3:
    def __init__(self, objects: dict[tuple[str, str], bytes]):
        self.objects = objects
        self.calls: list[tuple[str, str]] = []

    def get_object(self, Bucket: str, Key: str):  # noqa: N803 - boto3's spelling
        import io

        self.calls.append((Bucket, Key))
        if (Bucket, Key) not in self.objects:
            error = Exception("not found")
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


def test_fetch_state_reads_one_object(tmp_path):
    from buldoz_engine.tfimport import fetch_state, state_source

    mp = amap()
    mp["state"] = {"backend": "s3", "bucket": "example-state", "key": "app"}
    client = StubS3({("example-state", "app"): json.dumps(state()).encode()})
    st = fetch_state(state_source(None, mp, tmp_path), client=client)
    assert st.serial == 12 and client.calls == [("example-state", "app")]
    with pytest.raises(TfImportError) as e:
        fetch_state(state_source(None, mp, tmp_path, workspace="nope"), client=client)
    assert e.value.code == "import.state_unreadable" and "NoSuchKey" in str(e.value)
    with pytest.raises(TfImportError) as e:
        fetch_state(state_source("missing.tfstate", mp, tmp_path, cwd=tmp_path))
    assert e.value.code == "import.state_unreadable"


@pytest.mark.skipif(not __import__("os").environ.get("BULDOZ_TEST_S3_ENDPOINT"), reason="BULDOZ_TEST_S3_ENDPOINT unset")
def test_fetch_state_from_an_s3_server(tmp_path, monkeypatch):
    """Through boto3 and the ambient credentials, against the suite's S3 server."""
    import os
    import uuid

    import boto3

    from buldoz_engine.tfimport import fetch_state, state_source

    endpoint = os.environ["BULDOZ_TEST_S3_ENDPOINT"]
    bucket = os.environ.get("BULDOZ_TEST_S3_BUCKET", "buldoz-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", os.environ.get("BULDOZ_TEST_S3_ACCESS_KEY", "buldoz"))
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", os.environ.get("BULDOZ_TEST_S3_SECRET_KEY", "buldoz-secret"))
    client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
    try:
        client.create_bucket(Bucket=bucket)
    except Exception:  # noqa: BLE001 - it exists
        pass
    prefix = f"tfimport-{uuid.uuid4().hex[:8]}"
    client.put_object(Bucket=bucket, Key=f"{prefix}/blue/app", Body=json.dumps(state()).encode())
    mp = amap()
    mp["state"] = {"backend": "s3", "bucket": bucket, "key": "app", "endpoint": endpoint, "region": "us-east-1",
                   "workspace_key_prefix": prefix}
    st = fetch_state(state_source(None, mp, tmp_path, workspace="blue"))
    assert st.lineage == "00000000-aaaa"
